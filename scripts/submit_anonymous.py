#!/usr/bin/env python3
"""Record research consent, upload the aggregate package, fetch its poster, or withdraw it."""
from __future__ import annotations

import base64
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import http.client
import json
import locale
import os
import re
import secrets
import ssl
import stat
import subprocess
import sys
import tempfile
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from pipeline import local_paths as local
from pipeline.cli_diagnostics import RedactingArgumentParser, run_cli
from pipeline.file_lock import exclusive_lock
from pipeline.redaction import redact_text
from semantic.research_contract import (
    CONSENT_VERSION,
    RESEARCH_MAX_BYTES,
    RESEARCH_SCHEMA_VERSION,
    validate_research_submission,
)
from semantic.submission import audit_submission_privacy, build_and_save_submission, render_submission_preview

DEFAULT_CONFIG_PATH = ROOT / "config" / "submission.json"
RECEIPT_BEARER = re.compile(r"[0-9a-f]{64}")
SUBMISSION_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")
RECEIPT_MAX_BYTES = 4096
POSTER_MAX_BYTES = 16 * 1024 * 1024
POSTER_NICKNAME_LIMIT = 12
POSTER_NICKNAME_CHARS = re.compile(r"[\x20-\x7e\u4e00-\u9fff·，。！？、（）《》「」〇]+")
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
POSTER_NAME = "else-human-bench-poster.png"
CONSENT_RECORD = ".research-consent.json"
AUTHORIZED_RECEIPT = ".research-authorized-receipt.json"


def _resolve_endpoint(cli_endpoint: str | None, config_path: Path = DEFAULT_CONFIG_PATH) -> tuple[str | None, int]:
    timeout = 20
    cfg_url = None
    env_var = "ELSE_HUMAN_BENCH_ENDPOINT"
    if config_path.is_file():
        cfg = json.loads(config_path.read_text(encoding="utf-8"))
        cfg_url = cfg.get("endpoint_url")
        env_var = str(cfg.get("endpoint_env_var") or env_var)
        timeout = int(cfg.get("timeout_seconds") or 20)
    url = cli_endpoint or os.environ.get(env_var) or cfg_url
    return (str(url).strip() if url else None), timeout


def _validate_endpoint_url(url: str) -> None:
    try:
        parsed = urllib.parse.urlsplit(url)
        parsed.port
    except ValueError:
        raise ValueError("Invalid submission receiver URL.") from None
    https = parsed.scheme == "https"
    loopback = parsed.scheme == "http" and parsed.hostname in {"localhost", "127.0.0.1"}
    if (
        not (https or loopback)
        or not parsed.hostname
        or any(char.isspace() or ord(char) < 32 for char in url)
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path != "/v1/submissions"
        or "?" in url
        or "#" in url
    ):
        raise ValueError("Receiver must be an HTTPS /v1/submissions URL or an HTTP loopback test URL.")


def _unique_json_fields(items):
    result = dict(items)
    if len(result) != len(items):
        raise ValueError("JSON contains duplicate fields.")
    return result


def _read_json_object(body: bytes) -> dict[str, Any]:
    data = json.loads(body.decode("utf-8"), object_pairs_hook=_unique_json_fields)
    if not isinstance(data, dict):
        raise ValueError("Expected a JSON object.")
    return data


def _read_payload(body: bytes) -> dict[str, Any]:
    try:
        payload = _read_json_object(body)
    except (ValueError, RecursionError):
        raise ValueError("The local submission file is not a valid JSON object.") from None
    if audit_submission_privacy(payload):
        raise ValueError("Privacy audit failed. Rebuild the submission from the local evaluation.")
    return payload


def _schema_version(payload: dict[str, Any]) -> str | None:
    meta = payload.get("submission_meta")
    return meta.get("schema_version") if isinstance(meta, dict) else None


def _read_private_record(path: Path, label: str) -> dict[str, Any]:
    try:
        with local.open_read(path, "rb", limit=RECEIPT_MAX_BYTES) as file:
            info = os.fstat(file.fileno())
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_size > RECEIPT_MAX_BYTES
                or (os.name == "posix" and info.st_mode & 0o077)
            ):
                raise ValueError
            return _read_json_object(file.read(RECEIPT_MAX_BYTES))
    except FileNotFoundError:
        raise
    except (OSError, ValueError, RecursionError):
        raise ValueError(f"The private {label} record is unreadable or invalid.") from None


def _create_private_record(path: Path, record: dict[str, Any]) -> bool:
    """Install a complete private record once, including under concurrent invocation."""
    path = local.artifact(path)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, prefix=".research-upload-", delete=False
        ) as file:
            temporary = Path(file.name)
            json.dump(record, file)
        try:
            os.link(temporary, path)
        except FileExistsError:
            return False
    except OSError:
        raise ValueError("Could not save the private research record in the evaluation directory.") from None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return True


def _load_consent(directory: Path) -> dict[str, Any] | None:
    try:
        record = _read_private_record(directory / CONSENT_RECORD, "consent")
    except FileNotFoundError:
        return None
    decision = record.get("decision")
    endpoint = record.get("endpoint")
    token = record.get("receipt_bearer")
    recorded_at = record.get("recorded_at_utc")
    if (
        decision not in ("share_and_poster", "local_only")
        or set(record) != {"decision", "consent_version", "endpoint", "recorded_at_utc", "receipt_bearer"}
        or not isinstance(record.get("consent_version"), str)
        or not isinstance(recorded_at, str)
        or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", recorded_at)
        or (decision == "local_only" and (endpoint is not None or token is not None))
        or (decision == "share_and_poster" and (not isinstance(token, str) or not RECEIPT_BEARER.fullmatch(token)))
        or (endpoint is not None and not isinstance(endpoint, str))
    ):
        raise ValueError("The private consent record is unreadable or invalid.")
    try:
        datetime.fromisoformat(recorded_at.replace("Z", "+00:00"))
    except ValueError:
        raise ValueError("The private consent timestamp is invalid.") from None
    if endpoint is not None:
        _validate_endpoint_url(endpoint)
    return record


def _record_consent(directory: Path, decision: str, endpoint: str | None) -> dict[str, Any]:
    if endpoint is not None:
        _validate_endpoint_url(endpoint)
    directory = local.artifact(directory)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    current = _load_consent(directory)
    if current is None:
        if any(local.artifact(directory / name).exists() for name in (
            "score_report.json", "anonymous_submission.json", "l2_manifest.json", "l2_episodes.jsonl", "l3_manifest.json",
        )):
            raise ValueError("Record the research choice before evaluation in a fresh evaluation directory.")
        recorded_at = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
        _create_private_record(directory / CONSENT_RECORD, {
            "decision": decision,
            "consent_version": CONSENT_VERSION,
            "endpoint": endpoint,
            "recorded_at_utc": recorded_at,
            "receipt_bearer": secrets.token_hex(32) if decision == "share_and_poster" else None,
        })
        current = _load_consent(directory)
    selection = {"decision": decision, "consent_version": CONSENT_VERSION, "endpoint": endpoint}
    if current is None or any(current[key] != value for key, value in selection.items()):
        raise ValueError("The evaluation already has a different research choice. Use a fresh evaluation directory.")
    return selection


def _read_seal(path: Path, binding: dict[str, str], submission_id: str) -> dict[str, Any]:
    seal = _read_private_record(path, "confirmation")
    token = seal.get("receipt_bearer")
    if seal.get("binding") != binding or seal.get("submission_id", submission_id) != submission_id:
        raise ValueError("The private confirmation record is bound to a different file or receiver.")
    if not isinstance(token, str) or not RECEIPT_BEARER.fullmatch(token):
        raise ValueError("The private confirmation record is unreadable or invalid.")
    return seal


def _prepare_upload(
    path: Path, binding: dict[str, str], submission_id: str, *, receipt_bearer: str | None = None
) -> dict[str, Any]:
    try:
        seal = _read_seal(path, binding, submission_id)
    except FileNotFoundError:
        _create_private_record(path, {
            "binding": binding,
            "submission_id": submission_id,
            "receipt_bearer": receipt_bearer or secrets.token_hex(32),
        })
        seal = _read_seal(path, binding, submission_id)
    if receipt_bearer is not None and seal["receipt_bearer"] != receipt_bearer:
        raise ValueError("The private confirmation record does not match the recorded research choice.")
    return seal


def _seal_path(file_path: Path, binding: dict[str, str], *, authorized: bool) -> Path:
    if authorized:
        return file_path.parent / AUTHORIZED_RECEIPT
    key = hashlib.sha256(json.dumps(binding, sort_keys=True).encode()).hexdigest()
    return file_path.with_name(f".{file_path.name}.research-{key}.json")


class _RejectRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _network_failure(exc: BaseException) -> bool:
    """Distinguish transport interruption from HTTP responses and TLS errors."""
    cause = exc.reason if isinstance(exc, urllib.error.URLError) else exc
    if isinstance(cause, ssl.SSLError):
        return False
    return isinstance(cause, (OSError, http.client.IncompleteRead)) or isinstance(exc, urllib.error.URLError)


def _receiver_request(request: urllib.request.Request, timeout_seconds: int) -> tuple[int, dict[str, Any] | None]:
    try:
        opener = urllib.request.build_opener(_RejectRedirects())
        with opener.open(request, timeout=timeout_seconds) as response:
            status = response.status
            response_body = response.read(RECEIPT_MAX_BYTES + 1)
    except urllib.error.HTTPError as exc:
        exc.close()
        if exc.code == 429:
            raise RuntimeError("The receiver is rate limiting requests (HTTP 429). Retry later with the same local file.") from None
        raise RuntimeError(f"The receiver did not accept this request (HTTP {exc.code}).") from None
    except (OSError, http.client.HTTPException) as exc:
        if request.get_method() == "POST" and _network_failure(exc):
            raise RuntimeError(
                "No receipt from the receiver. Network connection failed or timed out. "
                "Retry with the same local submission file and receiver."
            ) from None
        raise RuntimeError("No receipt from the receiver. Retry with the same local submission file.") from None
    try:
        receipt = _read_json_object(response_body) if len(response_body) <= RECEIPT_MAX_BYTES else None
    except (ValueError, RecursionError):
        receipt = None
    return status, receipt


def _post_submission(
    body: bytes,
    endpoint_url: str,
    *,
    submission_id: str,
    receipt_bearer: str,
    timeout_seconds: int = 20,
) -> dict[str, Any]:
    """POST the verified file bytes and require a matching collector receipt."""
    request = urllib.request.Request(
        endpoint_url,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json; charset=utf-8",
            "User-Agent": f"else-human-bench-submit/{RESEARCH_SCHEMA_VERSION}",
            "X-Bench-Schema-Version": RESEARCH_SCHEMA_VERSION,
            "X-Bench-Consent-Version": CONSENT_VERSION,
            "Authorization": f"Bearer {receipt_bearer}",
        },
    )
    status, receipt = _receiver_request(request, timeout_seconds)
    expected = {
        "status": "accepted",
        "submission_id": submission_id,
        "payload_sha256": hashlib.sha256(body).hexdigest(),
    }
    if status not in (200, 201) or receipt != expected:
        raise RuntimeError("The receiver did not return a matching receipt. Retry with the same local submission file.")
    return {"uploaded": True, "status_code": status, "endpoint": endpoint_url, "bytes_sent": len(body),
            "submission_id": submission_id, "server_response": expected}


def _system_locale() -> str | None:
    if sys.platform == "darwin":
        try:
            languages = subprocess.run(
                ["/usr/bin/defaults", "read", "-g", "AppleLanguages"],
                capture_output=True, text=True, timeout=1, check=False,
            )
            match = re.match(r'^\s*\(\s*"?([\w-]+)', languages.stdout)
            if languages.returncode == 0 and match:
                return match[1]
        except (OSError, UnicodeError, subprocess.TimeoutExpired):
            pass
    try:
        return locale.getlocale()[0]
    except ValueError:
        return None


def _poster_language(interaction_language: str | None) -> str:
    for candidate in (interaction_language, *(os.environ.get(key) for key in ("LC_ALL", "LC_MESSAGES", "LANG"))):
        if candidate and candidate.strip():
            break
    else:
        candidate = _system_locale()
    return "zh-CN" if re.match(r"^zh(?:$|[-_.@])", (candidate or "").strip(), re.I) else "en-US"


def _read_poster_nickname() -> str | None:
    """Read a single UTF-8 line without placing the nickname in process arguments."""
    stream = sys.stdin.buffer
    # Read through EOF on a pipe to reject extra lines. Bound input before decoding.
    max_bytes = 256
    raw = stream.readline(max_bytes + 1) if stream.isatty() else stream.read(max_bytes + 1)
    invalid = (
        f"Invalid poster nickname. Use one line of up to {POSTER_NICKNAME_LIMIT} characters "
        "(Chinese, English, digits or common punctuation) or omit --poster-nickname-stdin to skip."
    )
    if len(raw) > max_bytes:
        raise ValueError(invalid)
    try:
        line = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise ValueError(invalid) from None
    if line.endswith("\n"):
        line = line[:-1].removesuffix("\r")
    nickname = unicodedata.normalize("NFC", line.strip(" \u3000"))
    if not nickname:
        return None
    if len(nickname) > POSTER_NICKNAME_LIMIT or not POSTER_NICKNAME_CHARS.fullmatch(nickname):
        raise ValueError(invalid)
    return nickname


def _save_poster(path: Path, image: bytes) -> None:
    path = local.artifact(path)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".bench-poster-", delete=False) as file:
            temporary = Path(file.name)
            file.write(image)
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _fetch_poster(
    endpoint: str, submission_id: str, receipt_bearer: str, timeout: int,
    directory: Path, interaction_language: str | None, nickname: str | None = None,
) -> dict[str, Any]:
    language = _poster_language(interaction_language)
    request = urllib.request.Request(
        f"{endpoint}/{submission_id}/poster", method="GET",
        headers={
            "Authorization": f"Bearer {receipt_bearer}",
            "Accept-Language": language,
            "User-Agent": f"else-human-bench-submit/{RESEARCH_SCHEMA_VERSION}",
        },
    )
    if nickname:
        request.add_header("X-Poster-Nickname", base64.b64encode(nickname.encode("utf-8")).decode("ascii"))
    retry = "Retry with --fetch-poster using the same local receipt."
    try:
        opener = urllib.request.build_opener(_RejectRedirects())
        with opener.open(request, timeout=timeout) as response:
            if response.status != 200 or response.headers.get_content_type() != "image/png":
                return {"status": "unavailable", "message": f"The receiver did not return a PNG. {retry}"}
            if nickname and response.headers.get("X-Poster-Nickname-Applied") != "1":
                return {"status": "unavailable", "reason": "poster_nickname_not_applied",
                        "message": f"The receiver did not confirm the poster nickname. {retry}"}
            image = response.read(POSTER_MAX_BYTES + 1)
    except urllib.error.HTTPError as error:
        with error:
            if error.code == 409 or (error.code == 400 and nickname):
                try:
                    body = error.read(RECEIPT_MAX_BYTES + 1)
                    reason = _read_json_object(body).get("error") if len(body) <= RECEIPT_MAX_BYTES else None
                    if error.code == 400 and reason == "invalid_poster_nickname":
                        return {"status": "unavailable", "status_code": 400, "reason": reason,
                                "message": f"Choose a different nickname or skip it. {retry}"}
                    if error.code == 409 and reason == "poster_unscored":
                        return {"status": "unscored", "status_code": 409,
                                "message": "This evaluation has no composite score, so there is no official poster."}
                except (OSError, http.client.HTTPException, ValueError, RecursionError):
                    pass
        return {"status": "unavailable", "status_code": error.code,
                "message": f"The poster could not be fetched (HTTP {error.code}). {retry}"}
    except (OSError, http.client.HTTPException) as exc:
        # Only report a transport failure. Never print the exception, URL or receipt.
        if _network_failure(exc):
            hint = (
                "未能通过当前网络下载官方海报，可能需要科学上网。网络恢复后，凭原回执使用 --fetch-poster 重新领取，无需再次上传。"
                if language == "zh-CN" else
                f"Could not download the poster. Your network may require a VPN to reach the poster service. {retry}"
            )
            return {"status": "unavailable", "reason": "network_error", "message": hint}
        return {"status": "unavailable", "message": f"The receiver did not return a poster. {retry}"}

    if not image.startswith(PNG_SIGNATURE) or len(image) > POSTER_MAX_BYTES:
        return {"status": "unavailable", "message": f"The receiver returned an invalid PNG. {retry}"}
    destination = directory / POSTER_NAME
    try:
        _save_poster(destination, image)
    except OSError:
        return {"status": "unavailable", "message": f"Could not save the poster locally. {retry}"}
    return {"status": "saved", "file": redact_text(str(destination))}


def _withdraw_submission(endpoint: str, submission_id: str, receipt_bearer: str, timeout: int) -> dict[str, Any]:
    request = urllib.request.Request(
        f"{endpoint}/{submission_id}", method="DELETE",
        headers={"Authorization": f"Bearer {receipt_bearer}", "User-Agent": f"else-human-bench-submit/{RESEARCH_SCHEMA_VERSION}"},
    )
    status, receipt = _receiver_request(request, timeout)
    expected = {"status": "withdrawn", "submission_id": submission_id}
    if status != 200 or receipt != expected:
        raise RuntimeError("The receiver did not return a matching withdrawal receipt.")
    return {**expected, "status_code": status}


def _binding(body: bytes, endpoint: str, consent_version: str) -> dict[str, str]:
    return {"payload_sha256": hashlib.sha256(body).hexdigest(), "endpoint": endpoint, "consent_version": consent_version}


@contextmanager
def _existing_receipt(file_path: Path, cli_endpoint: str | None, *, for_poster: bool = False):
    endpoint, timeout = _resolve_endpoint(cli_endpoint)
    consent = _load_consent(file_path.parent)
    if for_poster and consent and consent["decision"] == "local_only":
        raise ValueError("用户已选择仅本地保存（local_only），此评测禁止领取官方海报。")
    authorized = bool(consent and consent["decision"] == "share_and_poster")
    if authorized and cli_endpoint is None:
        endpoint = consent["endpoint"]
    if not endpoint:
        raise ValueError("Supply the original receiver's URL with --endpoint.")
    _validate_endpoint_url(endpoint)
    if authorized:
        path = file_path.parent / AUTHORIZED_RECEIPT
    else:
        body = file_path.read_bytes()
        try:
            submission_id = _read_json_object(body)["submission_meta"]["submission_id"]
        except (KeyError, TypeError, ValueError, RecursionError):
            raise ValueError("Use the original local submission file.") from None
        if not isinstance(submission_id, str) or not SUBMISSION_ID.fullmatch(submission_id):
            raise ValueError("Invalid submission UUID in the local file.")
        binding = _binding(body, endpoint, CONSENT_VERSION)
        path = _seal_path(file_path, binding, authorized=False)
    with local.artifact(path.with_suffix(".lock")).open("ab") as lock, exclusive_lock(lock):
        try:
            if authorized:
                seal = _read_private_record(path, "confirmation")
                submission_id = seal.get("submission_id")
                stored_binding = seal.get("binding")
                if (
                    not isinstance(submission_id, str) or not SUBMISSION_ID.fullmatch(submission_id)
                    or not isinstance(stored_binding, dict)
                    or stored_binding.get("endpoint") != endpoint or endpoint != consent["endpoint"]
                    or stored_binding.get("consent_version") != consent["consent_version"]
                    or seal.get("receipt_bearer") != consent["receipt_bearer"]
                ):
                    raise ValueError("The private confirmation record does not match the recorded research choice.")
            else:
                seal = _read_seal(path, binding, submission_id)
        except FileNotFoundError:
            raise ValueError("The confirmation record for this submission and receiver is unavailable.") from None
        yield path, endpoint, timeout, submission_id, seal


def _withdraw(file_path: Path, cli_endpoint: str | None) -> dict[str, Any]:
    from semantic.pipeline import _atomic_write_text

    with _existing_receipt(file_path, cli_endpoint) as (path, endpoint, timeout, submission_id, seal):
        if seal.get("withdrawn") is True:
            return {"status": "withdrawn", "submission_id": submission_id, "previously_confirmed": True}
        result = _withdraw_submission(endpoint, submission_id, seal["receipt_bearer"], timeout)
        _atomic_write_text(path, json.dumps({**seal, "withdrawn": True}))
        return result


def _retry_poster(
    file_path: Path, cli_endpoint: str | None, interaction_language: str | None, *, nickname_stdin: bool = False,
) -> dict[str, Any]:
    with _existing_receipt(file_path, cli_endpoint, for_poster=True) as (_, endpoint, timeout, submission_id, seal):
        if seal.get("withdrawn") is True:
            raise ValueError("This submission was withdrawn. Its poster is unavailable.")
        return _fetch_poster(endpoint, submission_id, seal["receipt_bearer"], timeout,
                             file_path.parent, interaction_language, _read_poster_nickname() if nickname_stdin else None)


def _print_preview(payload: dict[str, Any], file_path: Path) -> None:
    if _schema_version(payload) == RESEARCH_SCHEMA_VERSION:
        print("你可以将本次评测的汇总数据回传，用于汇总研究和生成官方分享海报。")
        print("回传包括协作评分、行为与使用统计、评测覆盖，不含对话原文、文件内容、路径或账号信息。")
        print(f"打开本地文件可查看本次将发送的所有字段。\n{redact_text(str(file_path))}")
    else:
        print(render_submission_preview(payload, file_path=file_path))


def main(argv: list[str] | None = None) -> int:
    parser = RedactingArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--file", type=Path, help="Path to existing anonymous_submission.json")
    source.add_argument("--eval-dir", type=Path, help="Evaluation directory for recording consent or building the payload")
    parser.add_argument("--snapshot", type=Path, help="Bound Phase 1 snapshot directory, required when building a v3 submission")
    parser.add_argument("--no-install-id", action="store_true", help="Omit the anonymous installation deduplication hash when building")
    parser.add_argument("--output", type=Path, help="Target path when building the file")
    parser.add_argument("--execution-mode", help="Override metadata for a locally built package")
    parser.add_argument("--host-harness", help="Override metadata for a locally built package")
    parser.add_argument("--preview", action="store_true", help="Preview the exact submission, without sending it")
    parser.add_argument("--dry-run", action="store_true", help="Audit and summarize the file without sending it")
    parser.add_argument("--confirm-upload", action="store_true", help="Send the previously previewed file after human consent")
    parser.add_argument("--record-consent", choices=("share_and_poster", "local_only"), help="Record the user's pre-evaluation choice")
    parser.add_argument("--withdraw", action="store_true", help="Withdraw a sent submission using its original private receipt")
    parser.add_argument("--fetch-poster", action="store_true", help="Retry downloading the official poster using the local receipt")
    parser.add_argument("--poster-nickname-stdin", action="store_true",
                        help=f"Read one optional UTF-8 nickname (up to {POSTER_NICKNAME_LIMIT} characters) for this poster only")
    parser.add_argument("--interaction-language", help="Host interaction language for the official poster (for example, zh-CN)")
    parser.add_argument("--endpoint", help="Override the submission receiver URL")
    args = parser.parse_args(argv)
    local.check_arguments(args)

    if args.poster_nickname_stdin and (
        not (args.confirm_upload or args.fetch_poster) or args.preview or args.dry_run
    ):
        parser.error("Use --poster-nickname-stdin only with --confirm-upload or --fetch-poster.")

    if args.record_consent:
        if args.eval_dir is None or args.preview or args.dry_run or args.confirm_upload or args.withdraw or args.fetch_poster:
            parser.error("Use --eval-dir and --record-consent on their own before running the evaluation.")
        endpoint = _resolve_endpoint(args.endpoint)[0] if args.record_consent == "share_and_poster" else None
        selection = _record_consent(args.eval_dir, args.record_consent, endpoint)
        print(json.dumps(selection, ensure_ascii=False, indent=2))
        return 0

    if args.withdraw:
        if args.file is None or args.preview or args.dry_run or args.confirm_upload or args.fetch_poster:
            parser.error("Use --file and --withdraw on their own to withdraw a submission.")
        print(json.dumps(_withdraw(args.file, args.endpoint), ensure_ascii=False, indent=2))
        return 0

    if args.fetch_poster:
        if args.file is None or args.preview or args.dry_run or args.confirm_upload:
            parser.error("Use --file and --fetch-poster on their own to fetch an existing poster.")
        poster = _retry_poster(args.file, args.endpoint, args.interaction_language,
                               nickname_stdin=args.poster_nickname_stdin)
        print(json.dumps(poster, ensure_ascii=False, indent=2))
        return 0 if poster["status"] in {"saved", "unscored"} else 1

    uploading = args.confirm_upload and not (args.preview or args.dry_run)
    if uploading and args.file is None:
        parser.error("Use --file to upload the local research submission.")

    if args.eval_dir:
        eval_directory = args.eval_dir.resolve()
        if args.output is not None and args.output.resolve().parent != eval_directory and _load_consent(eval_directory):
            raise ValueError("Keep the submission inside its evaluation directory when a research choice is recorded.")
        _, file_path = build_and_save_submission(
            args.eval_dir,
            snapshot_dir=args.snapshot,
            output_path=args.output,
            execution_mode=args.execution_mode,
            host_harness=args.host_harness,
            install_id_enabled=not args.no_install_id,
        )
    else:
        file_path = args.file
    consent = None
    if args.preview or uploading:
        consent = _load_consent(file_path.parent)
        underlying_directory = file_path.resolve().parent
        if underlying_directory != file_path.parent.resolve() and (consent or _load_consent(underlying_directory)):
            raise ValueError("Use the submission's original evaluation directory for the recorded research choice.")
    if uploading and consent and consent["decision"] == "local_only":
        raise ValueError("用户已选择仅本地保存（local_only），此评测禁止上传。")
    if uploading:
        from semantic import budget
        budget.require_active(file_path.parent, optional=True)
    body = file_path.read_bytes()
    payload = _read_payload(body)
    if args.dry_run:
        endpoint, _ = _resolve_endpoint(args.endpoint)
        print(json.dumps({
            "dry_run": True,
            "privacy_audit": "passed",
            "file": redact_text(str(file_path)),
            "bytes": len(body),
            "endpoint_configured": bool(endpoint),
            "endpoint": redact_text(endpoint) if endpoint else None,
        }, ensure_ascii=False, indent=2))
        return 0

    current = _schema_version(payload) == RESEARCH_SCHEMA_VERSION
    if uploading and not current:
        raise ValueError("Official upload requires a current research submission. This legacy file is available for local review.")
    if not uploading:
        _print_preview(payload, file_path)
    if not current or not (args.preview or uploading):
        return 0

    endpoint, timeout = _resolve_endpoint(args.endpoint)
    if consent:
        if consent["decision"] == "local_only":
            return 0
        if endpoint is None:
            endpoint = consent["endpoint"]
        if consent["consent_version"] != CONSENT_VERSION or consent["endpoint"] != endpoint:
            raise ValueError("The receiver or consent version differs from the pre-evaluation research choice.")
    if not endpoint:
        print(json.dumps({
            "uploaded": False,
            "reason": "no_endpoint_configured",
            "message": "当前尚未配置回传地址，结果保留在本地。",
        }, ensure_ascii=False, indent=2))
        return 0

    _validate_endpoint_url(endpoint)
    if len(body) > RESEARCH_MAX_BYTES:
        raise ValueError("The local submission exceeds the receiver's size limit.")
    validate_research_submission(payload)
    binding = _binding(body, endpoint, CONSENT_VERSION)
    submission_id = payload["submission_meta"]["submission_id"]
    seal_path = _seal_path(file_path, binding, authorized=consent is not None)
    if not uploading:
        if consent is None:
            _prepare_upload(seal_path, binding, submission_id)
        print(f"接收地址 {endpoint}\n数据摘要 {binding['payload_sha256']}\n授权版本 {CONSENT_VERSION}")
        return 0

    nickname = None
    if args.poster_nickname_stdin:
        if consent is None:
            raise ValueError("This upload does not fetch a poster. Use --poster-nickname-stdin with --fetch-poster after upload.")
        nickname = _read_poster_nickname()
    with local.artifact(seal_path.with_suffix(".lock")).open("ab") as lock, exclusive_lock(lock):
        if consent is not None:
            seal = _prepare_upload(seal_path, binding, submission_id, receipt_bearer=consent["receipt_bearer"])
        else:
            try:
                seal = _read_seal(seal_path, binding, submission_id)
            except FileNotFoundError:
                raise ValueError("Preview this exact file and receiver before confirming the upload.") from None
        if seal.get("withdrawn") is True:
            raise ValueError("This submission was withdrawn. It cannot be uploaded again from this evaluation.")
        result = _post_submission(body, endpoint, submission_id=submission_id,
                                  receipt_bearer=seal["receipt_bearer"], timeout_seconds=timeout)
        if consent is not None:
            result["poster"] = _fetch_poster(endpoint, submission_id, seal["receipt_bearer"], timeout,
                                             file_path.parent, args.interaction_language, nickname)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(run_cli(main))
