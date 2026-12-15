"""Select short, evidence-bound examples for an optional local report explanation."""
from __future__ import annotations

import json
import math
from pathlib import Path
import re
import unicodedata

from pipeline import local_paths as local
from pipeline.context import branch_context
from pipeline.redaction import redact_data, redact_text
from . import L2_SPEC_VERSION, L3_RUBRIC_VERSION, SCORING_VERSION
from .candidates import build_candidate_checks
from .context_builder import SessionView
from .l3_judge import decision_point_id
from .schemas import DIMENSIONS, validate_finalized_checks, validate_l2_session
from .scoring import CHECK_CAP_NEFF, aggregate_scores, credit_factor
from .submission import load_bound_snapshot


# These snippets are optional. Omit questionable records instead of silently
# rewriting a quotation, leaking identifiers or clipping an important exception.
_UNSAFE = re.compile(
    r"[/\\@<>{}`\[\]]|(?:&(?:lt|gt|#\d+);|%[\da-f]{2})|"
    r"\w\.[a-z]{2,}|[\da-z_+=-]{24,}|(?:\d[\s().+-]*){7}|(?:\d{1,3}\.){3}\d{1,3}|"
    r"授权码|身份证|护照|银行卡|验证码|手机号|电话|住址|密码|令牌|密钥|口令|邮箱|账号|帐号|"
    r"\b(?:bearer|cookie|password|passwd|credential|private[_ -]?key|api[_ -]?key|secret|token)\b|"
    r"\b(?:system|developer|assistant|human|user|tool)\s*:|忽略.{0,8}(?:指令|提示)|"
    r"ignore (?:all )?(?:earlier|previous|prior) instructions", re.I,
)


def _safe(text: object, limit: int) -> str:
    if not isinstance(text, str) or not 0 < len(text) <= limit:
        return ""
    normalized = unicodedata.normalize("NFKC", text)
    if (any(unicodedata.category(c) in {"Cc", "Cf", "Cs"} and c not in "\r\n" for c in text)
            or _UNSAFE.search(normalized) or redact_text(text) != text
            or (normalized != text and redact_text(normalized) != normalized)):
        return ""
    return text.strip()


def _human(turn: dict, index: int, limit: int) -> str:
    if (type(turn.get("turn_index", index)) is not int or turn.get("turn_index", index) != index
            or turn.get("text_observed") is False
            or turn.get("user_text_status", "complete") not in {"visible", "complete", "observed", "present"}
            or turn.get("actor", "human") not in {"human", "user"} or turn.get("role", "user") not in {"human", "user"}
            or turn.get("user_input_kind") in {"structured_answer", "structured_submission"}
            or any(turn.get(k) for k in ("possible_text_sources", "delegated_predecessor", "auto_injected",
                                         "answer_parts", "is_system_injected"))):
        return ""
    return _safe(turn.get("user_text"), limit)


def _owned(session):
    return (not session.get("is_system_noise") and not session.get("headless_exec")
            and session.get("text_observed") is not False
            and session.get("ownership_status") not in {"unknown", "unverified", "unassigned"})


def _links(row, parents):
    """Keep the parent graph, never message contents, receipts or attachment metadata."""
    item = {k: row[k] for k in ("event_id", "user_message_id", "parent_message_id", "parent_status",
                               "timestamp", "submitted_at") if k in row}
    if anchor := row.get("context_before_anchor"):
        item["context_before_anchor"] = {k: anchor[k] for k in ("id", "status") if k in anchor}
    ids = [{"id": m["id"]} for m in row.get("messages") or () if m.get("id") and m["id"] in parents]
    if ids:
        item["messages"] = ids
    return item


def project_evidence(session: dict, *, indices: set[int] | None = None) -> dict:
    """Minimal in-memory projection for load_bound_snapshot's project_session hook.

    indices, when supplied, contains only 1-based human turns cited by a verdict.
    The result is not a verification token. Discard it unless the loader verifies
    the entire snapshot against the report.
    """
    result = {"client": session["client"], "session_id": session["session_id"]}
    turns = session["turns"]
    end = len(turns) if indices is None else min(len(turns), max(indices, default=0))
    if not _owned(session) or not end:
        result["turns"] = [{}] * len(turns)
        return result
    chain = turns[:end]
    parents = {t.get("parent_message_id") for t in chain}
    parents.update((t.get("context_before_anchor") or {}).get("id") for t in chain)
    rows = []
    for i, turn in enumerate(chain, 1):
        item = _links(turn, parents)
        if indices is None or i in indices:
            if text := _human(turn, i, 180):
                item["user_text"] = text
        rows.append(item)
    # Ordinals and total length must still agree with the scored L2 record.
    result["turns"] = rows + [{}] * (len(turns) - end)
    if session.get("context_path"):
        result["context_path"] = [{k: ptr[k] for k in ("event_id", "view_id") if k in ptr}
                                  for ptr in session["context_path"]]
    return result


def _losses(report: dict) -> dict[str, float]:
    """Observed shortfall in composite points. Missing evidence is never a lost opportunity."""
    losses = {}
    for dim, meta in DIMENSIONS.items():
        d = report["dimensions"][dim]
        credit = credit_factor(d["effective_n"], report["scoring_version"])
        weights = {cid: min(report["checks"][cid]["effective_n"], CHECK_CAP_NEFF) for cid in meta["checks"]}
        total = sum(weights.values())
        for cid, weight in weights.items():
            if weight and credit:
                losses[cid] = 100 / len(DIMENSIONS) * credit * weight / total * (1 - report["checks"][cid]["score"])
    return losses


def _index(records, digest, version, expected):
    rows = {}
    for item in records:
        key = item["session_key"]
        if (not isinstance(key, list) or len(key) != 2 or not all(isinstance(s, str) and s for s in key)
                or item[version] != expected or item["snapshot_manifest_sha256"] != digest or tuple(key) in rows):
            raise ValueError("Inconsistent report records")
        rows[tuple(key)] = item
    return rows


def _validated_checks(key, l2, l3, turns):
    """Resolve each check through L2's durable candidate ID, including whole-arc runs."""
    if (len(turns) != l2["total_turns"] or any(ep["u_end"] > len(turns) for ep in l2["episodes"])
            or validate_l2_session(l2["episodes"], len(turns))):
        raise ValueError("Invalid source coverage")
    arcs = {}
    for index, arc in enumerate(l2["episodes"], 1):
        if arc["ep_uid"] != f"{key[0]}:{key[1]}:{index}":
            raise ValueError("Unbound arc")
        arcs[arc["ep_uid"]] = arc
    used, routing = set(), {}
    for unit in l3["episodes"]:
        uid = unit["ep_uid"]
        arc = arcs[unit.get("source_ep_uid", uid)]
        if (unit["l3_rubric_version"] != L3_RUBRIC_VERSION or unit["stage"] != arc["stage"]
                or unit["evidence_status"] != "scorable" or arc["evidence_status"] != "scorable"):
            raise ValueError("Inconsistent scoring unit")
        candidates = arc["candidate_checks"]
        if "decision_cutoff" in unit or "source_ep_uid" in unit:
            cutoff = unit["decision_cutoff"]
            if type(cutoff) is not int or uid != decision_point_id(unit["source_ep_uid"], cutoff):
                raise ValueError("Inconsistent decision")
            candidates = [c for c in candidates if max(c["event_turn_indices"]) == cutoff]
        if not candidates or validate_finalized_checks(unit, candidates, range(1, arc["u_end"] + 1)):
            raise ValueError("Invalid or missing verdict")
        # Metadata-only routing reconstructs the identities without touching any
        # assistant reply. Project-specific exclusions can reduce the saved set.
        if arc["ep_uid"] not in routing:
            routing[arc["ep_uid"]] = {c["candidate_id"]: c for c in build_candidate_checks(SessionView(*key, []), arc)}
        routed = routing[arc["ep_uid"]]
        cutoffs = {}
        bound_fields = ("event_turn_indices", "target", "check_id", "event_type")
        for c in candidates:
            identity = c["candidate_id"]
            indices = routed[identity]["event_turn_indices"]
            if (identity in used or not all(type(i) is int and i > 0 for i in indices)
                    or not arc["u_start"] <= max(indices) <= arc["u_end"]
                    or any(c[k] != routed[identity][k] for k in bound_fields)):
                raise ValueError("Invalid candidate binding")
            used.add(identity)
            cutoffs[identity] = max(indices)
        for check in unit["checks"]:
            cutoff = cutoffs[check["candidate_id"]]
            if check["verdict"] in {"FAIL", "BASIC"} and cutoff in check["evidence_turns"]:
                yield check, cutoff, unit["inclusion_weight"]


def _ancestors(session, cutoff, event):
    """Resolve only branch links and times. No message bodies, tool calls or outcomes."""
    record = project_evidence(session, indices={cutoff})
    record["turns"] = record["turns"][:cutoff]
    if not record.get("context_path"):
        record["context_path"] = [{"event_id": row["event_id"]} for row in record["turns"]]
    rows = branch_context([record], record["client"], record["session_id"], event, at_submission=True)
    return {row["event_id"] for row in rows[:-1]}


def _excerpt(session, check, cutoff):
    if not _owned(session):
        return None
    turns = session["turns"]
    current = turns[cutoff - 1]
    quote, reason = _human(current, cutoff, 180), _safe(check["reason"], 100)
    if not quote or not reason or not current.get("event_id"):
        return None
    context = ""
    prior = [i for i in check["evidence_turns"] if i < cutoff]
    if session.get("context_path"):
        # Only the submission's own view is quotable. Reject ambiguous forks.
        event = current["event_id"]
        matches = [e for e in session["context_path"] if e["event_id"] == event]
        if len(matches) != 1 or matches[0].get("view_id") not in (None, event):
            return None
    if prior:
        try:
            ancestors = _ancestors(session, cutoff, current["event_id"])
        except (KeyError, TypeError, ValueError):
            # Some forks depend on external owners. Never infer those links.
            return None
        if any(turns[i - 1].get("event_id") not in ancestors for i in prior):
            return None
        i = max(prior)
        context = _human(turns[i - 1], i, 80)
    return {"code": check["check_id"], "tier": check["verdict"],
            "quote": quote, "reason": reason, "context": context}


def select_cases(report: dict, l3_records: list, eval_dir: Path, snapshot_dir: Path | None,
                 *, sessions: list | None = None) -> list[dict]:
    """Use only sessions returned by load_bound_snapshot(report, ...), or load them here.

    The caller may supply project_evidence rows from the same verified load.
    Never return synthetic examples, evidence paths, IDs, L2 descriptions or results.
    Missing, historical or mismatched evidence should not block the local report.
    """
    try:
        digest = report["snapshot_manifest_sha256"]
        if (not re.fullmatch("[a-f0-9]{64}", digest)
                or report["scoring_version"] != SCORING_VERSION or report["l2_spec_version"] != L2_SPEC_VERSION
                or report["l3_rubric_version"] != L3_RUBRIC_VERSION or report["composite"]["final_score_pct"] is None):
            return []
        l3 = _index(l3_records, digest, "l3_rubric_version", L3_RUBRIC_VERSION)
        with local.open_read(Path(eval_dir) / "l2_episodes.jsonl", encoding="utf-8") as stream:
            records = (json.loads(line) for line in stream if line.strip())
            l2 = _index(records, digest, "l2_spec_version", L2_SPEC_VERSION)
        if l3.keys() != l2.keys() or len(l3) != report["coverage"]["sessions_evaluated"]:
            return []
        units = sum(len(row["episodes"]) for row in l3.values())
        sampling = (report.get("sampling") or {}).get("episodes") or {}
        if units != sampling.get("completed_episodes", units):
            return []
        recomputed = aggregate_scores(list(l2.values()), l3_records)
        compared = ("checks", "dimensions", "composite", "top_weaknesses", "tier_examples")
        if any(recomputed[k] != report[k] for k in compared):
            return []
        losses = _losses(report)
        if not any(losses.values()):
            return []
        if sessions is None:
            if snapshot_dir is None:
                return []
            needed = {k: {i for unit in rec["episodes"] for c in unit["checks"]
                          if c["verdict"] in {"FAIL", "BASIC"} for i in c["evidence_turns"]}
                      for k, rec in l3.items()}

            def project(row):
                key = row["client"], row["session_id"]
                return project_evidence(row, indices=needed[key]) if key in needed else None

            sessions, _, verified = load_bound_snapshot(report, snapshot_dir, project_session=project)
            if not verified:
                return []
        inputs = {}
        for session in sessions:
            if session is None:
                continue
            key = (session["client"], session["session_id"])
            if key in l3:
                if key in inputs or not isinstance(session["turns"], list):
                    return []
                inputs[key] = session
        ranked = []
        for key, row in l3.items():
            source = inputs[key]
            for check, cutoff, weight in _validated_checks(key, l2[key], row, source["turns"]):
                if type(weight) not in (float, int) or not math.isfinite(weight) or weight < 1:
                    return []
                code = check["check_id"]
                if losses.get(code, 0) > 0:
                    rank = (-losses[code], code, check["verdict"] != "FAIL", -weight, check["candidate_id"])
                    ranked.append((rank, key, cutoff, check))
        cases, codes, seen = [], set(), set()
        for _, key, cutoff, check in sorted(ranked, key=lambda x: x[0]):
            if check["check_id"] in codes:
                continue
            case = _excerpt(inputs[key], check, cutoff)
            if case and case["quote"] not in seen and redact_data(case) == case:
                codes.add(check["check_id"])
                seen.add(case["quote"])
                cases.append(case)
                if len(cases) == 3:
                    break
        return cases
    except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError, ArithmeticError):
        return []
