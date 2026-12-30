"""Local preflight and explicit one-run approval shared by both execution tracks."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import secrets
import tempfile
import time

from pipeline import local_paths as local
from pipeline.file_lock import exclusive_lock
from .context_builder import SnapshotEvidence, build_session_view, index_session_turns
from .cost_model import api_scenario, estimate, preview_text
from .quota import read_meter, reference_projection
from .repeated_inputs import index_repeated_inputs
from .run_modes import LIGHT_DECISIONS, LIGHT_SESSIONS
from .sampler import DEFAULT_MAX_SESSIONS, SAMPLING_DESIGN_VERSION, decision_limit, plan_semantic_sample

FILE = "run_budget.json"
GUI = "host_subagent"
SUBSCRIPTIONS = ("codex_cli", "claude_cli")
PAID = ("openai_http", "anthropic_http")
STOP = "stats_only"
SCHEMA = 1


def _hash(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True, allow_nan=False).encode()).hexdigest()


def _manifest_digest(snapshot):
    with local.open_read(Path(snapshot) / "manifest.json", "rb", limit=1024**2) as fp:
        return hashlib.sha256(fp.read()).hexdigest()


def save(path, data):
    """Private aggregate-only record. Check paths before creating anything."""
    path = local.artifact(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, encoding="utf-8", delete=False) as file:
        temp = Path(file.name)
        json.dump(data, file, ensure_ascii=False, indent=2, allow_nan=False)
        file.write("\n")
    try:
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


@contextmanager
def lock(folder, name=".budget.lock"):
    folder = local.artifact(folder)
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    with local.artifact(folder / name).open("ab") as stream, exclusive_lock(stream):
        yield


def read(folder, *, required=True):
    try:
        with local.open_read(local.artifact(Path(folder) / FILE), "rb", limit=256*1024) as fp:
            state = json.load(fp)
    except FileNotFoundError:
        if not required:
            return None
        raise ValueError("请先运行 preflight 并等待用户确认本次预算。") from None
    if (not isinstance(state, dict) or state.get("schema") != SCHEMA
            or not isinstance(state.get("quote"), dict) or _hash(state["quote"]) != state.get("quote_hash")
            or state.get("choice") not in (None, STOP, *state["quote"]["options"])):
        raise ValueError("本地预算记录不完整，请重新预检。")
    return state


def _endpoint(args, backend):
    if backend not in PAID:
        return None
    env, default = (("OPENAI_BASE_URL", "https://api.openai.com/v1") if backend == "openai_http"
                    else ("ANTHROPIC_BASE_URL", "https://api.anthropic.com"))
    return (args.base_url or os.environ.get(env) or default).rstrip("/")


def _config(args, backend):
    # Never persist model gateway URLs, custom model IDs, client/session filters
    # or paths. Requiring the same flags also guards explicit paid evaluation.
    fields = {k: getattr(args, k, None) for k in (
        "seed", "limit", "full", "max_sessions", "max_decisions", "max_episodes", "sample_stratified",
        "workers", "session_id", "client",
    )}
    if backend == GUI:
        fields.update({k: getattr(args, k) for k in ("judge_model", "soft_max_bytes", "max_items_per_shard")})
    else:
        fields.update({k: getattr(args, k) for k in (
            "model", "l2_model", "l3_model", "reasoning_effort", "batch", "skip_canary", "max_retries",
            "codex_judge_only", "focused_context",
        )})
        fields["endpoint"] = _endpoint(args, backend)
    return _hash([backend, SAMPLING_DESIGN_VERSION, fields])


def _selected(args, sessions):
    result = [s for s in sessions if (not args.client or s["client"] in args.client)
              and (not args.session_id or s["session_id"] in args.session_id
                   or f"{s['client']}:{s['session_id']}" in args.session_id)]
    return result[:args.limit]


def _reference(folder, args):
    if not folder:
        return None
    from .run_usage import load
    prior = read(folder)
    data = load(folder, prior)
    if not data or data.get("running") or data.get("meter_incomplete") or data["starts"] != 1:
        return None
    pair = data.get("quota_sample")
    models = [args.l2_model or args.model, args.l3_model or args.model]
    if not pair or not all(models) or prior["quote"]["backend"] != "codex_cli":
        return None
    ids = [f"codex_cli:{name}:effort={args.reasoning_effort or 'low'}" for name in models]
    if pair.get("models") != _hash(ids):
        return None
    return prior["quote"]["id"], pair


def prepare(args, preflight, sessions, telemetry, manifest):
    """Use the very same first-stage draw and envelope builders, with no judge."""
    from .pipeline import _extract_d5_session_context
    if (min(args.workers, args.max_sessions, args.max_retries, args.max_items_per_shard,
            args.soft_max_bytes) < 1
            or any(x is not None and x < 1 for x in (args.max_decisions, args.max_episodes, args.sample_stratified))
            or (args.limit is not None and args.limit < 0) or (args.full and args.sample_stratified is not None)):
        raise ValueError("请检查抽样、并发与重试参数。")
    backend = args.backend
    if backend == "auto":
        backend = next(iter(preflight["local_cli_harnesses"]), GUI)
    host_billing = getattr(args, "host_billing", None)
    host_overhead = getattr(args, "host_overhead_tokens", None)
    if backend != GUI and (host_billing is not None or host_overhead is not None):
        raise ValueError("仅 host_subagent 支持宿主计费方式和固定开销。")
    if host_billing not in (None, "unknown", "api", "subscription") or (
            host_overhead is not None and (type(host_overhead) is not int or not 0 <= host_overhead <= 2**53 - 1)):
        raise ValueError("请检查宿主计费方式，固定开销须为非负整数。")
    if args.quota_reference and not (backend == "codex_cli" and args.read_quota):
        raise ValueError("请在 Codex 订阅预检时用 --read-quota 核对历史窗口。")
    if backend == GUI and args.focused_context:
        raise ValueError("缩短证据实验需要支持自动补证的 CLI。")
    if backend == GUI and not args.judge_model:
        # Just discovering a GUI track should not require a model request.
        return {"status": "needs_host_model", "backend": GUI,
                "message_zh": "请用 --judge-model 指定宿主模型。先核对是否按用量收费，"
                              "已知时可加 --host-billing api 或 subscription 重新预检。"}
    if backend in PAID and not (args.model or (args.l2_model and args.l3_model)):
        raise ValueError("按量 API 预检须显式指定两阶段的模型。")
    filtered = _selected(args, sessions)
    custom = (args.max_sessions != DEFAULT_MAX_SESSIONS or args.sample_stratified is not None
              or args.max_decisions is not None or args.max_episodes is not None)
    mode = "full" if args.full else "custom" if custom else "standard"
    models = [args.l2_model or args.model, args.l3_model or args.model]
    quote = {"id": secrets.token_hex(8), "snapshot": manifest, "config": _config(args, backend),
             "manifest": _manifest_digest(args.snapshot), "backend": backend, "seed": args.seed,
             "workers": args.workers, "billing": "api" if backend in PAID else "subscription",
             "gui_model": _hash(args.judge_model) if backend == GUI else None,
             "read_quota": bool(backend == "codex_cli" and args.read_quota),
             "options": {}, "windows": [], "created": int(time.time())}
    if backend == GUI:
        quote.update(billing=host_billing or "unknown", host_overhead_tokens=host_overhead)
    evidence = SnapshotEvidence(args.snapshot)
    owners = index_session_turns(sessions)
    repeated = index_repeated_inputs(sessions)
    pool = {}
    for kind in (("standard", "light", "full") if mode == "standard" else (mode,)):
        full = kind == "full"
        cap = LIGHT_SESSIONS if kind == "light" else (args.sample_stratified or args.max_sessions)
        plan = plan_semantic_sample(filtered, max_sessions=cap, salt=str(args.seed), force_full=full,
                                    light=kind == "light",
                                    raw_telemetry=telemetry)
        if not plan.selected_sessions:
            break
        views = []
        for s in plan.selected_sessions:
            key = (s["client"], s["session_id"])
            if key not in pool:
                pool[key] = build_session_view(sessions, s, owners_by_event=owners, evidence=evidence,
                    repeated_inputs=repeated, d5_context=_extract_d5_session_context(telemetry, *key))
            views.append(pool[key])
        points = (None if full or args.max_episodes else LIGHT_DECISIONS if kind == "light"
                  else args.max_decisions or decision_limit(len(views)))
        item = estimate(views, points=points, workers=args.workers, api=backend in PAID,
                        host_overhead=host_overhead,
                        batch=args.max_items_per_shard > 1 if backend == GUI else args.batch,
                        probe=backend == GUI or not args.skip_canary)
        if not item["l2_requests"]:
            continue
        item["max_sessions"] = None if full else cap
        item["arc_limit"] = None if full else args.max_episodes
        item["roster"] = _hash(sorted(v.target_key for v in views))
        item["api_price"] = api_scenario(backend, models, _endpoint(args, backend), item["tokens"]["reference"])
        quote["options"][kind] = item
    if not quote["options"]:
        return {"status": "no_model_work", "message_zh": "没有可发送给模型的有效对话。仅保留本机使用统计。"}
    if quote["read_quota"]:
        reference = _reference(args.quota_reference, args)
        quote["windows"], match = read_meter(reference[0] if reference else None)
        if reference and match and reference[1].get("match") == match:
            for item in quote["options"].values():
                item["window_estimates"] = reference_projection(reference[1], quote["windows"], item["tokens"])
    quote["message_zh"] = preview_text(quote)
    if args.output:
        with lock(args.output):
            previous = read(args.output, required=False)
            if previous and previous["choice"] is not None:
                if (previous["quote"]["config"] != quote["config"]
                        or previous["quote"]["snapshot"] != manifest
                        or (host_overhead is not None and previous["quote"].get("host_overhead_tokens") != host_overhead)
                        or (host_billing is not None and previous["quote"]["billing"] != host_billing)):
                    raise ValueError("已有选择与本次预检不匹配，请在新评测目录重新预检。")
                return public(previous)
            save(args.output / FILE, {"schema": SCHEMA, "quote": quote, "quote_hash": _hash(quote), "choice": None})
    return public({"quote": quote, "choice": None})


def public(state):
    if state.get("revision"):
        return state["revision"]
    if state.get("choice") == STOP:
        return {"status": "stopped", "choice": STOP, "message_zh": "已停止后续评测，仅保留本地统计。"}
    quote = state["quote"]
    host, message = {}, quote["message_zh"]
    if quote["backend"] == GUI:
        # In older quotes the subscription flag was a default, not a verified account type.
        host = {"billing": quote["billing"] if "host_overhead_tokens" in quote else "unknown",
                "host_overhead_tokens": quote.get("host_overhead_tokens")}
        if "host_overhead_tokens" not in quote:
            message = preview_text({**quote, **host})
    return {"status": "awaiting_confirmation" if state["choice"] is None else
            "stopped" if state["choice"] == STOP else "approved",
            "choice": state["choice"], "quote_id": quote["id"], "backend": quote["backend"],
            "message_zh": message, "windows": quote["windows"], **host,
            "options": {mode: {k: v for k, v in item.items() if k != "roster"}
                        for mode, item in quote["options"].items()}}


def confirm(output, quote_id, choice):
    with lock(output):
        state = read(output)
        quote = state["quote"]
        pending = state.get("revision")
        if pending:
            if quote_id != pending["quote_id"] or choice not in ("continue", STOP):
                raise ValueError("请核对追加预算编号并明确选择继续或停止。")
            if choice == STOP:
                state["choice"] = STOP
            else:
                state["approved_high"] = pending["proposed_high"]
            del state["revision"]
            save(output / FILE, state)
            return {"status": "stopped" if choice == STOP else "approved", "mode": state["choice"]}
        if quote_id != quote["id"] or choice not in (*quote["options"], STOP):
            raise ValueError("请选择刚才预检中提供的模式，并核对预算编号。")
        if state["choice"] is not None and state["choice"] != choice:
            raise ValueError("当前目录已确认其他选项，请勿复用。")
        if state["choice"] is None:
            state.update(choice=choice, confirmed_at=int(time.time()))
            save(output / FILE, state)
        return {"status": "stopped" if choice == STOP else "approved", "mode": choice, "backend": quote["backend"]}


def require_active(folder, *, backend=None, snapshot=None, optional=False):
    state = read(folder, required=not optional)
    if not state:
        return None
    if state.get("revision"):
        from .run_usage import BudgetPause
        raise BudgetPause(state["revision"])
    if not state["choice"] or state["choice"] == STOP:
        raise ValueError("用户尚未确认运行预算或已选择只看本地使用统计，禁止派发和回传。")
    quote = state["quote"]
    if backend and quote["backend"] != backend:
        raise ValueError("本次预算未确认该执行通道。")
    if snapshot and _manifest_digest(snapshot) != quote["manifest"]:
        raise ValueError("快照已更换，请重新预检。")
    return state


def apply(args, *, gui=False, canary=False):
    """Fail before calibration, before a paid API and before any worker export."""
    state = require_active(args.output, snapshot=getattr(args, "snapshot", None))
    quote = state["quote"]
    if gui:
        if (quote["backend"] != GUI or _hash(args.judge_model) != quote["gui_model"]
                or getattr(args, "l3_judge_model", None) not in (None, args.judge_model)):
            raise ValueError("当前宿主模型与已确认的预算不一致。")
        if getattr(args, "workers", quote["workers"]) != quote["workers"]:
            raise ValueError("分片并发与预检预算不一致。")
        if canary:
            return state
    else:
        if args.backend == "auto" and quote["backend"] in SUBSCRIPTIONS:
            args.backend = quote["backend"]
        if args.allow_paid_api or args.backend != quote["backend"] or args.backend == GUI:
            raise ValueError("请使用已确认的执行通道，不允许自动启用付费 API。")
    if _config(args, quote["backend"]) != quote["config"]:
        raise ValueError("参数与已确认的预算不一致，请按预检时的参数运行。")
    if state["choice"] == "light":
        args.max_sessions = LIGHT_SESSIONS
        args.max_decisions = LIGHT_DECISIONS
    elif state["choice"] == "full":
        args.full = True
        args.max_episodes = args.max_decisions = None
    return state


def verify_draw(state, views, manifest):
    quote = state["quote"]
    expected = quote["options"][state["choice"]]["roster"]
    if quote["snapshot"] != manifest or _hash(sorted(v.target_key for v in views)) != expected:
        raise ValueError("实际抽样与预算预览不一致，请重新预检。")
