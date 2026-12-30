"""Native GUI worker dispatch, bound receipts, two-stage sampling and checkpoints."""
from __future__ import annotations

from collections import Counter, deque
from functools import wraps
import hashlib
import json
import re
import os
import subprocess
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any

from pipeline import local_paths as local
from pipeline.file_lock import exclusive_lock
from pipeline.redaction import redact_data, redact_text

from . import L2_SPEC_VERSION, L3_RUBRIC_VERSION, worker_pages
from .action_review import (
    MAX_ROWS as REVIEW_MAX_ROWS, JOINT_RULES, METHOD_RULES, OBJECT_RULES, activity_rules, apply_reviews, batch_identity,
    pack_reviews, planned_points, review_prompt, rules_hash as review_rules_hash, validate_review,
)
from .cache import SemanticCache
from .canary import (
    DEFAULT_CANARY_CACHE_PATH,
    build_canary_case_view,
    load_canary_suite,
    probe_l2_candidate,
    probe_l3_candidate,
)
from .context_builder import SnapshotEvidence, SessionView, build_session_view, index_session_turns, load_snapshot_sessions
from .repeated_inputs import d5_cue_keys, index_repeated_inputs
from .method_evidence import design_coverage, method_change_keys
from .l2_segmenter import (
    L2_BATCH_MAX_SESSIONS,
    pack_l2_work_units,
    plan_l2_windows,
    _attach_episode_metadata,
    _render_window_prompt,
    _split_readable_and_gap_runs,
    prompt_sha256 as l2_prompt_sha256,
    stitch_window_episodes,
    valid_l2_episodes,
)
from .l3_judge import (
    L3InputTooLarge,
    _finalize_episode_judgement,
    _decision_inputs,
    _packet_ids,
    _restore_packet_ids,
    decision_point_id,
    finalize_decision_judgement,
    group_candidates_by_decision,
    build_candidate_checks,
    legacy_l3_prompt_sha256,
    prompt_sha256 as l3_prompt_sha256,
    slice_l3_rubric,
)
from .llm_client import LLMBackend, LLMCallResult, LLMError, _find_binary, subscription_cli_ready
from .model_router import detect_available_harnesses
from .pipeline import _extract_d5_session_context
from .sampler import (
    DEFAULT_MAX_SESSIONS, SAMPLING_DESIGN_VERSION, SamplingPlan, compute_snapshot_gap_stats, decision_limit,
    plan_decision_sample, plan_decision_sample_v6, plan_episode_sample, plan_semantic_sample,
)
from .schemas import hydrate_l3_response, validate_finalized_checks, validate_l2_session, validate_l2_window, validate_l3_output
from .scoring import CAPTURE_DEGRADED_GAP_RATIO, aggregate_scores, render_profile_markdown
from .submission import build_and_save_submission, render_submission_preview

DEFAULT_SOFT_MAX_BYTES = 38000
DEFAULT_MAX_ITEMS_PER_SHARD = 5
DEFAULT_TARGET_WORKERS = 12
LOW_LOG_MIN_SCORABLE_SESSIONS = 5
LOW_LOG_MIN_SCORABLE_TURNS = 10
_L3_WORKER_PROTOCOL = "candidate_rules_v1"
_L3_WORKER_OUTPUT = """## 分片执行与输出契约

1. 完整读取分配到的 shard JSON 文件，若分次读取则读到 EOF。
2. 按 `items[]` 逐项判定。一个 item 是同一工作弧在一个决策时点的候选组。只使用当前 item 的证据、轮号和候选对象，禁止引用同包其他 item 的材料或判定。若含 `validation_feedback`，按该 item 的反馈修正。
3. 每个候选恰好返回一次，只输出当前 item 的 `candidate_id` 短号及下列判定字段。程序按短号回填题号、事件和对象。
   - `verdict`（仅 D1-C2 和 D3-C3 可以输出 `NO_OPPORTUNITY`）
   - `actor_attribution`（取 `human_authored` / `human_selected_ai_proposal` / `human_conditional_delegation` / `upstream_agent_prompt_excluded` / `model_only_uncredited` 之一；`NO_OPPORTUNITY` 用 `human_authored`）
   - `evidence_turns`（`STRONG`、`BASIC`、`FAIL` 必须非空且全部落在当前 item 的轮次内；`EXCLUDED_MODEL_ONLY` 和 `NO_OPPORTUNITY` 可为空）
   - `reason`（最多 25 字的一句定性，严禁抄写长原话）
4. 将完整回执写入 `output_path`。顶层为 `{"binding": <原样复制输入的 binding 对象>, "results": {"<item_id>": {"checks": [...]}}}`。`results` 必须恰好覆盖全部 `item_id`。确认文件已写入后回复 `DONE <shard_id> (<N> items)`。
"""


def _json_text(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, indent=2) + "\n"


def _atomic_replace_text(path: Path, text: str) -> None:
    path = local.artifact(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", newline="\n", dir=path.parent, delete=False) as tmp:
        tmp.write(text)
        tmp_path = Path(tmp.name)
    try:
        os.replace(tmp_path, path)
    finally:
        tmp_path.unlink(missing_ok=True)


def _atomic_write_json(path: Path, data: Any) -> None:
    _atomic_replace_text(path, _json_text(redact_data(data)))


def _atomic_write_jsonl(path: Path, records: list[dict]) -> None:
    _atomic_replace_text(path, "".join(json.dumps(redact_data(row), ensure_ascii=False) + "\n" for row in records))


def _locked_eval_dir(output_dir):
    odir = local.artifact(output_dir)
    if redact_text(str(odir)) != str(odir):
        raise ValueError("Choose a GUI output path without credential-like text.")
    odir.mkdir(mode=0o700, parents=True, exist_ok=True)
    return local.artifact(odir / ".bridge.lock").open("ab")


def _serialized_stage(func):
    """One cooperating publisher at a time, including calibration on the same eval directory."""
    @wraps(func)
    def run(snapshot_dir, output_dir, **kwargs):
        with _locked_eval_dir(output_dir) as lock, exclusive_lock(lock):
            if kwargs.get("budget_state") is not None:
                # A first-batch estimate may have paused dispatch while this
                # command was waiting for the bridge lock.
                from . import budget
                current = budget.require_active(output_dir, backend=budget.GUI, snapshot=snapshot_dir)
                if current["quote_hash"] != kwargs["budget_state"]["quote_hash"]:
                    raise ValueError("Budget changed while waiting. Check the current plan.")
                kwargs["budget_state"] = current
            return redact_data(func(snapshot_dir, output_dir, **kwargs))
    return run


def _serialized_canary(func):
    @wraps(func)
    def run(output_dir, **kwargs):
        with _locked_eval_dir(output_dir) as lock, exclusive_lock(lock):
            return redact_data(func(output_dir, **kwargs))
    return run


class _DictReplayBackend(LLMBackend):
    """Use only the response to the exact synthetic prompt the production judge now requests."""
    backend_name = "host_subagent_replay"

    def __init__(self, model_id: str, by_prompt: dict[str, dict]) -> None:
        self._model_id = model_id
        self.by_prompt = by_prompt

    @property
    def model_id(self) -> str:
        return self._model_id

    def _call_once(self, *, system_prompt: str, user_prompt: str, schema: dict, schema_name: str) -> LLMCallResult:
        if user_prompt not in self.by_prompt:
            raise LLMError("No matched GUI worker receipt for this synthetic prompt.")
        return LLMCallResult(data=self.by_prompt[user_prompt], backend=self.backend_name,
                             model=self._model_id, latency_ms=1, usage={})


def _subscription_cli_ready(harness: str) -> bool:
    return subscription_cli_ready(harness, find_binary=_find_binary, run=subprocess.run)


def preflight_snapshot(
    snapshot_dir: Path | str,
    *,
    output_dir: Path | str | None = None,
    budget_args=None,
) -> dict[str, Any]:
    """Inspect an L1 snapshot for low-log / web-only readiness and available execution tracks."""
    sdir = Path(snapshot_dir)
    canon_path = local.checked(sdir / "canonical_sessions.jsonl")
    if not canon_path.is_file():
        return {
            "readiness_status": "empty_or_web_only",
            "total_sessions": 0,
            "scorable_sessions": 0,
            "total_turns": 0,
            "scorable_turns": 0,
            "gap_ratio": 1.0,
            "clients_detected": [],
            "local_cli_harnesses": [],
            "recommended_track": "stop_friendly_notice",
            "friendly_message_zh": (
                "没有找到本次扫描生成的 agent 会话记录，暂时无法评测。请确认扫描已完成，且使用了对应的结果目录。"
            ),
        }

    sessions, raw_telemetry, manifest_sha = load_snapshot_sessions(sdir)
    total_sessions = len(sessions)
    sample_preview = plan_semantic_sample(sessions, max_sessions=DEFAULT_MAX_SESSIONS,
                                          salt=str(getattr(budget_args, "seed", 20261127)),
                                          raw_telemetry=raw_telemetry)
    sp_meta = sample_preview.metadata
    scorable_sessions = sp_meta["total_scorable_sessions"]
    metadata_only_sessions = sp_meta["excluded_non_scorable_sessions"].get("metadata_only", 0)
    gap = sp_meta["full_snapshot_gap_stats"]
    total_turns, gap_turns = gap["total_turns"], gap["gap_turns"]
    scorable_turns = total_turns - gap_turns
    gap_ratio = gap["gap_ratio"]
    clients_counts = Counter(str(s.get("client") or "unknown") for s in sessions)

    if scorable_sessions == 0:
        status = "empty_or_web_only"
        msg = (
            "本次扫描没有找到可供评测的 agent 对话内容。可以先查看 source_coverage.md，了解哪些记录能在本机读取。"
        )
    elif gap_ratio > CAPTURE_DEGRADED_GAP_RATIO:
        status = "capture_degraded"
        msg = (
            f"共找到 {total_sessions} 场会话。{total_turns} 轮对话中有 {gap_turns} 轮缺少可读内容"
            f"（{gap_ratio:.1%}），本次不计算综合分。仍可查看使用统计，并对可读片段继续评测。"
        )
    elif scorable_sessions < LOW_LOG_MIN_SCORABLE_SESSIONS or scorable_turns < LOW_LOG_MIN_SCORABLE_TURNS:
        status = "low_log_warning"
        msg = (
            f"本次可读记录较少，共 {scorable_sessions} 场会话、{scorable_turns} 轮对话。"
            "可以继续评测，但部分维度可能因样本不足而无法单独显示分数。"
        )
    else:
        status = "ready"
        msg = (
            f"从 {len(clients_counts)} 个来源找到 {total_sessions} 场会话，"
            f"其中 {scorable_sessions} 场会话、{scorable_turns} 轮对话可供评测。"
        )

    cli_harnesses = []
    if status == "empty_or_web_only":
        recommended_track = "stop_friendly_notice"
    else:
        try:
            cli_harnesses = [h for h, _reason in detect_available_harnesses(allow_paid_api=False)
                             if _subscription_cli_ready(h)]
        except LLMError:
            pass
        recommended_track = "local_cli" if cli_harnesses else "host_subagent"

    res = {
        "readiness_status": status,
        "snapshot_manifest_sha256": manifest_sha,
        "total_sessions": total_sessions,
        "scorable_sessions": scorable_sessions,
        "metadata_only_sessions": metadata_only_sessions,
        "total_turns": total_turns,
        "scorable_turns": scorable_turns,
        "unscorable_gap_turns": gap_turns,
        "gap_ratio": round(gap_ratio, 4),
        "clients_detected": dict(sorted(clients_counts.items(), key=lambda kv: -kv[1])),
        "sampling_preview": {
            "default_max_sessions": DEFAULT_MAX_SESSIONS,
            "will_sample": sp_meta["sampled_sessions"] < sp_meta["total_scorable_sessions"],
            "policy": sp_meta["policy"],
            "total_scorable_sessions": sp_meta["total_scorable_sessions"],
            "planned_sampled_sessions": sp_meta["sampled_sessions"],
            "default_max_decisions": decision_limit(sp_meta["sampled_sessions"]),
        },
        "active_days": ((raw_telemetry.get("M1") or {}).get("active_days")) if raw_telemetry else None,
        "local_cli_harnesses": cli_harnesses,
        "recommended_track": recommended_track,
        "friendly_message_zh": msg,
    }
    if budget_args is not None and status != "empty_or_web_only":
        from .budget import prepare
        res["budget"] = prepare(budget_args, res, sessions, raw_telemetry, manifest_sha)
    if output_dir is not None:
        _atomic_write_json(Path(output_dir) / "preflight.json", res)
    return res


def _gui_canary_key(stage, model, suite_id, suite_sha, input_sha, *, prompt_sha=None):
    return dict(stage_kind=f"host_canary_{stage}", manifest_sha256=suite_sha,
                spec_version=L2_SPEC_VERSION if stage == "l2" else L3_RUBRIC_VERSION,
                judge_model=model, prompt_sha256=prompt_sha or _gui_prompt_sha(stage), target_key=f"{suite_id}:{input_sha}")


def _l3_items(view: SessionView, ep: dict, candidates: list[dict], item_prefix: str) -> list[dict]:
    groups = list(_decision_inputs(view, ep, candidates))
    items = []
    for cutoff, routing, prompt, valid in groups:
        item_id = item_prefix if len(groups) == 1 else f"{item_prefix}::at:{cutoff}"
        items.append({"item_id": item_id, "decision_turn": cutoff, "target_key": view.target_key, "candidates": routing,
                      "valid_turns": sorted(valid), "prompt": prompt})
    return items


def _selected_l3_units(pairs, plan, *, by_decision: bool):
    for view, record in pairs:
        for episode in record["episodes"]:
            ep_uid = episode["ep_uid"]
            if by_decision:
                cutoffs = plan.selected_points.get(ep_uid)
                if cutoffs:
                    candidates = build_candidate_checks(view, episode)
                    for cutoff, group in group_candidates_by_decision(episode, candidates):
                        if cutoff in cutoffs:
                            yield view, episode, decision_point_id(ep_uid, cutoff), cutoff, group
            elif ep_uid in plan.selected_ids:
                yield view, episode, ep_uid, None, build_candidate_checks(view, episode)


@_serialized_canary
def export_canary_pack(
    output_dir: Path | str,
    *,
    judge_model: str,
    suite_path: Path | str | None = None,
    canary_cache_path: Path | str | None = DEFAULT_CANARY_CACHE_PATH,
) -> dict[str, Any]:
    """Issue the entire synthetic suite in two independently bound stage packets."""
    cdir = local.artifact(Path(output_dir) / "canary")
    suite, sha = load_canary_suite(suite_path)
    suite_id = suite["canary_suite_id"]
    items = {"l2": [], "l3": []}
    cases_requested = {"l2": 0, "l3": 0}
    for case in suite["cases"]:
        view, _ = build_canary_case_view(case)
        cid = case["case_id"]
        turns = [t for rk, rt in _split_readable_and_gap_runs(view.turns) if rk == "scorable" for t in rt]
        if turns:
            items["l2"].append({"item_id": cid, "expected_turn_indices": [t.turn_index for t in turns],
                                "prompt": _render_window_prompt(view, turns)})
            cases_requested["l2"] += 1
        case_items = []
        for ep in case["gold_l2_episodes"]:
            prefix = cid if len(case["gold_l2_episodes"]) == 1 else f"{cid}:{ep['ep_uid']}"
            case_items.extend(_l3_items(view, ep, build_candidate_checks(view, ep), prefix))
        items["l3"].extend(case_items)
        cases_requested["l3"] += bool(case_items)
    run_id = uuid.uuid4().hex
    # Replay and cache identities must use the same bytes as the published canary packets.
    items = redact_data(items)
    if canary_cache_path is not None:
        with SemanticCache(canary_cache_path) as cache:
            hits = [cache.get(**_gui_canary_key(stage, judge_model, suite_id, sha, _digest(items[stage]))) for stage in ("l2", "l3")]
        if all(hit and hit[0].get("passed") for hit in hits):
            _atomic_write_json(cdir / "manifest.json", {"run_id": run_id, "cached": True, "judge_model": judge_model,
                                                      "canary_sha256": sha})
            summary = {"cached": True, "run_id": run_id, "passed": True, "judge_model": judge_model,
                       "canary_suite_id": suite_id, "canary_sha256": sha, "calibration_status": "calibrated",
                       "prompt_sha256": {stage: _gui_prompt_sha(stage) for stage in ("l2", "l3")},
                       "l2_canary": hits[0][0], "l3_canary": hits[1][0]}
            _atomic_write_json(cdir / "canary_result.json", summary)
            return summary

    result = {"run_id": run_id, "cached": False, "judge_model": judge_model, "canary_suite_id": suite_id, "canary_sha256": sha}
    for stage in ("l2", "l3"):
        binding = _binding(stage, judge_model, sha, run_id)
        directory = cdir / (stage + "_shards") / run_id
        shards = [_write_shard(directory, "shard_0000", items[stage], binding, DEFAULT_SOFT_MAX_BYTES)]
        result[stage + "_shards"] = shards
        result[stage + "_binding"] = binding
        result[stage + "_case_count"] = cases_requested[stage]
    _atomic_write_json(cdir / "manifest.json", result)
    local.artifact(cdir / "canary_result.json").unlink(missing_ok=True)
    return result


@_serialized_canary
def score_canary_pack(
    output_dir: Path | str,
    *,
    judge_model: str,
    suite_path: Path | str | None = None,
    canary_cache_path: Path | str | None = DEFAULT_CANARY_CACHE_PATH,
) -> dict[str, Any]:
    cdir = local.artifact(Path(output_dir) / "canary")
    suite, sha = load_canary_suite(suite_path)
    manifest = _read_json(cdir / "manifest.json")
    if manifest.get("judge_model") != judge_model or manifest.get("canary_sha256") != sha:
        raise ValueError("Current calibration manifest is for a different model or suite.")
    if manifest.get("cached"):
        result = _read_json(cdir / "canary_result.json")
        l2_prompt = _gui_prompt_sha("l2")
        allowed_prompts = [{"l2": l2_prompt, "l3": _gui_prompt_sha("l3", compact=compact)}
                           for compact in (True, False)]
        if result.get("run_id") != manifest["run_id"] or result.get("prompt_sha256") not in allowed_prompts:
            raise ValueError("Calibration cache export is out of date; export new calibration packets.")
        return result
    summary = {"cached": False, "run_id": manifest["run_id"], "judge_model": judge_model, "canary_suite_id": suite["canary_suite_id"],
               "canary_sha256": sha, "prompt_sha256": {stage: _gui_prompt_sha(stage) for stage in ("l2", "l3")}}
    for stage, probe in (("l2", probe_l2_candidate), ("l3", probe_l3_candidate)):
        bind = manifest[stage + "_binding"]
        if not _binding_matches(bind, stage, judge_model, sha, manifest["run_id"]):
            raise ValueError("Synthetic probe manifest identity has changed; export a new calibration.")
        summary["prompt_sha256"][stage] = bind["prompt_sha256"]
        items, outputs, _ = _read_shards({"binding": bind, "shards": manifest[stage + "_shards"]}, cdir)
        if items.keys() != outputs.keys():
            raise ValueError(f"Missing or mismatched {stage} calibration receipts; complete the active calibration.")
        legacy_l3 = stage == "l3" and bind.get("worker_protocol") != _L3_WORKER_PROTOCOL
        replay = _DictReplayBackend(judge_model, {
            it["prompt"]: outputs[key] for key, it in items.items()
            if not legacy_l3 or not validate_l3_output(outputs[key], it["candidates"], set(it["valid_turns"]))
        })
        score = probe(replay, suite_path=suite_path, workers=1, max_retries=1)
        summary[stage + "_canary"] = score
        if canary_cache_path is not None and score["passed"]:
            with SemanticCache(canary_cache_path) as cache:
                cache.put(**_gui_canary_key(stage, judge_model, suite["canary_suite_id"], sha,
                                            _digest(list(items.values())), prompt_sha=bind["prompt_sha256"]), payload=score)
    passed = sum(summary[stage + "_canary"]["passed"] for stage in ("l2", "l3"))
    summary["passed"] = passed == 2
    summary["calibration_status"] = ("uncalibrated", "partial_calibrated", "calibrated")[passed]
    _atomic_write_json(cdir / "canary_result.json", summary)
    return summary


def _load_selected_views(
    snapshot_dir: Path | str,
    *,
    session_ids: set[str] | None = None,
    clients: set[str] | None = None,
    limit: int | None = None,
    max_sessions: int | None = DEFAULT_MAX_SESSIONS,
    force_full: bool = False,
    stratified_sample: int | None = None,
    sample_seed: int = 20261127,
    light: bool = False,
) -> tuple[list[SessionView], dict[str, Any], str, dict[str, float], dict[str, Any]]:
    sessions, raw_telemetry, manifest_sha = load_snapshot_sessions(snapshot_dir)
    filtered = sessions
    if session_ids:
        filtered = [s for s in filtered if s.get("session_id") in session_ids
                    or f"{s['client']}:{s['session_id']}" in session_ids]
    if clients:
        filtered = [s for s in filtered if s.get("client") in clients]

    if force_full and stratified_sample is not None:
        raise ValueError("--full and --sample-stratified are mutually exclusive")
    if limit is not None:
        if limit < 0:
            raise ValueError("--limit must be nonnegative")
        filtered = filtered[:limit]
    repeated_inputs = index_repeated_inputs(sessions)
    plan = plan_semantic_sample(filtered, max_sessions=max_sessions if stratified_sample is None else stratified_sample,
                                salt=str(sample_seed), force_full=force_full, light=light,
                                d5_cues=d5_cue_keys(sessions, raw_telemetry, repeated_inputs),
                                raw_telemetry=raw_telemetry)
    selected = plan.selected_sessions
    sampling_meta = {**plan.metadata, "total_snapshot_sessions": len(sessions),
                     "full_snapshot_gap_stats": compute_snapshot_gap_stats(sessions), "selected_sessions": len(selected),
                     "filtered_run": (clients is not None or session_ids is not None or limit is not None
                                      or raw_telemetry.get("limited_sources") is True)}
    if limit is not None:
        sampling_meta["limit_applied"] = limit

    evidence = SnapshotEvidence(snapshot_dir)
    owners = index_session_turns(sessions)
    views = [
        build_session_view(
            sessions,
            s,
            owners_by_event=owners, evidence=evidence, repeated_inputs=repeated_inputs,
            d5_context=_extract_d5_session_context(raw_telemetry, str(s.get("client")), str(s.get("session_id"))),
        )
        for s in selected
    ]
    return views, raw_telemetry, manifest_sha, plan.session_weights, sampling_meta


def _digest(value: Any) -> str:
    encoded = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def _worker_guide(stage: str) -> str:
    guide = Path(__file__).resolve().parents[1] / "skills/else-human-bench/references" / f"{stage}_worker_prompt.md"
    return guide.read_text(encoding="utf-8")


_REVIEW_PROTOCOL = "action-review-v1"
_REVIEW_OUTPUT = """

读取分片 input_path，逐项处理。每个 item 有独立的 prompt 数组，id 是数组内短号。
不混用不同 item 的证据。若有 validation_feedback，按反馈纠正结构错误。
将 JSON 写到分片中的 output_path。完整复制 binding。每个 item_id 必须且只能返回一次。
格式 {"binding": <原 binding>, "results": {"<item_id>": {"items": [{"id": 0, "remove": []}]}}}。
若需移除，remove 中每条是 {"claim":"本项的单个代号","reason":"spec","quote":"本轮原话"}，勿添加其他字段。
"""
_JOINT_GUIDE = JOINT_RULES + """

不打分。逐项读取 input_path，将 JSON 写到 output_path。若有 validation_feedback，按反馈纠正结构错误。
完整复制 binding，每个 item_id 必须且只能返回一次。本包独立核对同轮的两个决定，不能读取其他分片。
格式 {"binding": <原 binding>, "results": {"<item_id>": {"items": [{"id":0,"direction":"","scope":"","kind":"neither"}]}}}。
"""


def _review_guide(items):
    # One packet per worker, including on retry. The mode is bound to the input digest.
    if len(items) != 1:
        raise ValueError("Review shards require exactly one packet")
    item = items[0]
    if item.get("mode") == "overlap":
        return _JOINT_GUIDE
    if item.get("mode") in {"action", "method"}:
        rows = json.loads(item["prompt"])
        claims = {code for entry in rows for code in entry["claims"]}
        rules = activity_rules(claims) if item["mode"] == "action" else METHOD_RULES
        if any(row.get("objects") for row in rows):
            rules += OBJECT_RULES
        return rules + _REVIEW_OUTPUT
    raise ValueError("Unknown action review mode")


def _gui_prompt_sha(stage: str, *, compact: bool = True) -> str:
    if stage == "action_review":
        return _digest([review_rules_hash(), _REVIEW_OUTPUT, _JOINT_GUIDE, _REVIEW_PROTOCOL])
    if stage == "l2":
        base = _digest([l2_prompt_sha256(), review_rules_hash()])
    else:
        base = l3_prompt_sha256() if compact else legacy_l3_prompt_sha256()
    sources = [base, _worker_guide(stage)]
    if stage == "l3" and compact:
        sources.extend((_L3_WORKER_PROTOCOL, _L3_WORKER_OUTPUT))
    return _digest(sources)


def _binding(stage: str, model: str, snapshot_sha: str, run_id: str, *, compact: bool = True) -> dict:
    if redact_text(model) != model:
        raise ValueError("GUI judge identifier contains credential-like text.")
    tier = model.casefold().replace("-", "_")
    if stage == "l2" and any(token in tier for token in ("flash_lite", "hydrogen")):
        raise ValueError("L2 requires a balanced host model; this ultra-light tier is unsupported.")
    binding = {
        "run_id": run_id,
        "stage": stage,
        "snapshot_manifest_sha256": snapshot_sha,
        "judge_model": model,
        "spec_version": L2_SPEC_VERSION if stage in ("l2", "action_review") else L3_RUBRIC_VERSION,
        "prompt_sha256": _gui_prompt_sha(stage, compact=compact),
    }
    if stage == "l3" and compact:
        binding["worker_protocol"] = _L3_WORKER_PROTOCOL
    if stage == "action_review":
        binding["worker_protocol"] = _REVIEW_PROTOCOL
    return binding


def _binding_matches(binding: dict, stage: str, model: str, snapshot_sha: str, run_id: str) -> bool:
    compact = binding.get("worker_protocol") == _L3_WORKER_PROTOCOL
    original_binding = {key: value for key, value in binding.items() if key != "selection_sha256"}
    return original_binding == _binding(stage, model, snapshot_sha, run_id, compact=compact)


def _l3_selection_sha(manifest: dict) -> str:
    fields = ("l2_run_id", "l2_records_sha256", "l2_sampling_sha256", "episode_weights", "ep_meta", "sampling_meta")
    return _digest(redact_data([manifest[key] for key in fields]))


def _l2_sampling_sha(manifest: dict) -> str:
    fields = ("max_episodes", "max_decisions", "sample_salt", "session_weights", "sampling_meta")
    return _digest([manifest.get(key) for key in fields])


def _l3_shard_prompt(items: list[dict]) -> str:
    if not items:
        return "本分片没有候选判定。将原样 binding 与空 results 写到 output_path。\n"
    check_ids = {candidate["check_id"] for item in items for candidate in item["candidates"]}
    guide = slice_l3_rubric(_worker_guide("l3"), check_ids)
    rubric, marker, _ = guide.partition("\n输出必须是严格 JSON。")
    if not marker:
        raise ValueError("L3 worker guide lacks its output section.")
    return redact_text(rubric.rstrip() + "\n\n" + _L3_WORKER_OUTPUT)


def _shard_payload(directory: Path, name: str, items: list[dict], stage_binding: dict) -> dict:
    return {"shard_id": name, "binding": {**stage_binding, "shard_id": name, "input_sha256": _digest(items)},
            "output_path": str(local.artifact(directory / f"{name}_out.json")), "items": items}


def _page_fields(inp, packet, guide, *, write=None):
    # An opaque routing label, not a replacement for packet, rules and run verification.
    code = _digest(["worker-pages-v1", packet["binding"]])[:16]
    return worker_pages.publish_or_check(inp, packet, guide, code, write=write)


def _write_shard(directory: Path, name: str, items: list[dict], stage_binding: dict, soft_max_bytes: int) -> dict:
    inp = local.artifact(directory / f"{name}.json")
    # Digest what is actually sent, including cleaned retry feedback, before first writing any bytes.
    packet = _shard_payload(directory, name, redact_data(items), stage_binding)
    _atomic_write_json(inp, packet)
    size = inp.stat().st_size
    shard = {"shard_id": name, "input_path": str(inp), "output_path": packet["output_path"], "binding": packet["binding"],
             "item_ids": [it["item_id"] for it in packet["items"]], "item_count": len(items),
             "size_kb": round(size / 1024, 1), "needs_multi_read": size > soft_max_bytes}
    guide = None
    if stage_binding.get("worker_protocol") in (_L3_WORKER_PROTOCOL, _REVIEW_PROTOCOL):
        prompt_path = inp.with_name(f"{name}_prompt.md")
        guide = (_review_guide(packet["items"]) if stage_binding["worker_protocol"] == _REVIEW_PROTOCOL
                 else _l3_shard_prompt(packet["items"]))
        _atomic_replace_text(prompt_path, guide)
        shard["worker_prompt_path"] = str(prompt_path)
    elif stage_binding["stage"] == "l2":
        guide = _worker_guide("l2")
    if guide and items:
        shard.update(_page_fields(inp, packet, guide, write=_atomic_replace_text))
    return shard


def _round_robin_sessions(items: list[dict]):
    queues = {}
    for item in items:
        queues.setdefault(item["target_key"], deque()).append(item)
    active = deque(queues.values())
    while active:
        queue = active.popleft()
        yield queue.popleft()
        if queue:
            active.append(queue)


def _plan_shards(odir: Path, items: list[dict], binding: dict, soft_max_bytes: int, max_items: int,
                 *, prefix: str = "shard", start: int = 0) -> list[tuple[Path, str, list[dict]]]:
    """Compute the actual worker batches before requesting any budget extension."""
    if soft_max_bytes < 1 or max_items < 1:
        raise ValueError("soft_max_bytes and max_items_per_shard must be positive")
    directory = odir / (binding["stage"] + "_shards") / binding["run_id"]
    shards = []
    pending = []
    session_keys = set()
    isolate_sessions = binding["stage"] == "l3"
    items = redact_data(items)  # Size estimates below use the post-redaction UTF-8 packets.
    ordered = _round_robin_sessions(items) if isolate_sessions else items
    for item in ordered:
        name = f"{prefix}_{start + len(shards):04d}"
        split = len(pending) >= max_items or (isolate_sessions and item["target_key"] in session_keys)
        if pending and not split:
            candidate = _shard_payload(directory, name, [*pending, item], binding)
            split = len(_json_text(candidate).encode("utf-8")) > soft_max_bytes
        if split:
            shards.append((directory, name, pending))
            pending = []
            session_keys.clear()
        pending.append(item)
        session_keys.add(item["target_key"])
    if pending:
        name = f"{prefix}_{start + len(shards):04d}"
        shards.append((directory, name, pending))
    return shards


def _write_shards(odir: Path, items: list[dict], binding: dict, soft_max_bytes: int, max_items: int,
                  *, prefix: str = "shard", start: int = 0) -> list[dict]:
    plan = _plan_shards(odir, items, binding, soft_max_bytes, max_items, prefix=prefix, start=start)
    return [_write_shard(folder, name, group, binding, soft_max_bytes) for folder, name, group in plan]


def _read_json(path: Path | str):
    with local.open_read(path, "rb") as stream:
        return json.load(stream)


def _read_shards(manifest: dict, root=None, *, read_only=False) -> tuple[dict, dict, dict]:
    """Only accept packets listed in the active manifest, including its explicitly issued retries."""
    items, results, issues = {}, {}, {}
    for shard in manifest["shards"] + manifest.get("retry_shards", []):
        inp = Path(shard["input_path"])
        out = Path(shard["output_path"])
        identity = manifest["binding"]
        if root is not None:
            stage = identity["stage"]
            if (stage not in {"l2", "l3", "action_review"} or not re.fullmatch("[a-f0-9]{32}", identity["run_id"])
                    or not re.fullmatch(r"(?:shard|retry)_[0-9]+", shard["shard_id"])
                    or inp != local.absolute(root) / (stage + "_shards") / identity["run_id"] / (shard["shard_id"] + ".json")):
                raise ValueError("GUI packet is outside the active run.")
        if out != inp.with_name(shard["shard_id"] + "_out.json"):
            raise ValueError("GUI receipt is outside the active run.")
        local.artifact(inp)
        local.artifact(out)
        packet = _read_json(inp)
        if (not isinstance(packet, dict) or not isinstance(packet.get("items"), list)
                or not all(isinstance(it, dict) and isinstance(it.get("item_id"), str)
                           and isinstance(it.get("prompt"), str) for it in packet["items"])):
            raise ValueError("Invalid exported shard contents.")
        if packet != redact_data(packet):
            raise ValueError("This shard predates credential redaction; re-export the affected stage.")
        expected = {**manifest["binding"], "shard_id": shard["shard_id"], "input_sha256": _digest(packet["items"])}
        if (packet.get("shard_id") != shard["shard_id"] or packet.get("binding") != expected
                or shard.get("binding") != expected):
            raise ValueError("Exported shard was modified or belongs to another run; re-export the stage.")
        ids = {it["item_id"] for it in packet["items"]}
        if ids != set(shard["item_ids"]) or len(ids) != len(packet["items"]):
            raise ValueError("Exported item IDs do not match the manifest.")
        for it in packet["items"]:
            items.setdefault(it["item_id"], it)
            # A late reply cannot take the place of a re-issued task.
            if "receipt_id" in shard:
                results.pop(it["item_id"], None)
                issues.pop(it["item_id"], None)
        if (inp.name != shard["shard_id"] + ".json" or inp.parent.name != expected["run_id"]
                or out != inp.with_name(shard["shard_id"] + "_out.json")
                or packet.get("output_path") != str(out) or local.absolute(inp) != inp or local.absolute(out) != out):
            raise ValueError("GUI receipt path does not match the actively bound shard.")
        guide = None
        if expected.get("worker_protocol") in (_L3_WORKER_PROTOCOL, _REVIEW_PROTOCOL):
            prompt_path = inp.with_name(f"{shard['shard_id']}_prompt.md")
            guide = (_review_guide(packet["items"]) if expected["worker_protocol"] == _REVIEW_PROTOCOL
                     else _l3_shard_prompt(packet["items"]))
            if (shard.get("worker_prompt_path") != str(prompt_path) or local.artifact(prompt_path) != prompt_path
                    or not prompt_path.is_file() or prompt_path.read_text(encoding="utf-8") != guide):
                raise ValueError("Exported worker rules were modified or are missing; re-export the stage.")
        elif expected["stage"] == "l2":
            guide = _worker_guide("l2")
        if "read_paths" in shard or "receipt_id" in shard:
            if not guide or any(shard.get(k) != v for k, v in _page_fields(inp, packet, guide).items()):
                raise ValueError("Worker page manifest does not match the active packet.")
        try:
            receipt = _read_json(out)
        except FileNotFoundError:
            continue
        except (ValueError, UnicodeError):
            receipt = None
        original = receipt
        receipt = worker_pages.expand_receipt(receipt, packet, shard.get("receipt_id"))
        if not isinstance(receipt, dict) or receipt.get("binding") != expected:
            issues.update(dict.fromkeys(ids, "missing or mismatched receipt binding"))
            continue
        # A GUI worker writes its own file. Only its verified active receipt is
        # eligible for atomic sanitation, even when the worker supplied extra diagnostics.
        clean_receipt = redact_data(receipt)
        if not read_only and clean_receipt != original:
            _atomic_write_json(out, clean_receipt)
        payload = clean_receipt.get("results")
        if not isinstance(payload, dict) or not ids.issuperset(payload):
            issues.update(dict.fromkeys(ids, "receipt contains unassigned results or lacks an item map"))
            continue
        # A correctly bound but interrupted worker may return only some items.
        # Keep its known results, and let per-item validators request only the gaps.
        issues.update(dict.fromkeys(ids.difference(payload), "missing item in bound receipt"))
        results.update(payload)
    return items, results, issues


def _retry_failed(manifest_path: Path, manifest: dict, errors: list[dict], items: dict) -> list[dict]:
    previous = manifest.setdefault("retry_shards", [])
    retry_items = [{**items[error["item_id"]], "validation_feedback": error["errors"]} for error in errors]
    max_items = 1 if manifest["binding"]["stage"] == "l2" else manifest.get("max_items_per_shard", 1)
    retries = _write_shards(manifest_path.parent, retry_items, manifest["binding"], manifest["soft_max_bytes"],
                            max_items, prefix="retry", start=len(previous))
    previous.extend(retries)
    _atomic_write_json(manifest_path, manifest)
    return retries


def _valid_cached_l2(hit, view, judge_model, prompt_sha, manifest_sha, cache_key):
    if hit is None:
        return False
    payload, meta = hit
    return (meta.get("input_sha256") == cache_key and meta.get("payload_sha256") == _digest(payload)
            and payload.get("session_key") == view.session_key and payload.get("total_turns") == len(view.turns)
            and payload.get("judge_model") == judge_model and payload.get("prompt_sha256") == prompt_sha
            and payload.get("l2_spec_version") == L2_SPEC_VERSION and payload.get("snapshot_manifest_sha256") == manifest_sha
            and valid_l2_episodes(view, payload.get("episodes")))


def _l3_cache_key(manifest_sha, judge_model, prompt_sha, meta):
    return dict(stage_kind="l3", manifest_sha256=manifest_sha, spec_version=L3_RUBRIC_VERSION,
                judge_model=judge_model, prompt_sha256=prompt_sha, target_key=meta["cache_key"])


def _l3_valid_turns(meta):
    return {cid: set(group["valid_turns"]) for group in meta["groups"].values() for cid in group["id_map"].values()}


def _read_l3_checkpoint(cache, manifest_sha, judge_model, prompt_sha, unit_id, meta):
    hit = cache.get(**_l3_cache_key(manifest_sha, judge_model, prompt_sha, meta))
    if hit is None:
        return None
    record = hit[0]
    if (record.get("ep_uid") != unit_id or record.get("prompt_sha256") != prompt_sha
            or record.get("judge_model") != judge_model
            or record.get("source_ep_uid") != meta.get("source_ep_uid")
            or record.get("decision_cutoff") != meta.get("decision_cutoff")
            or validate_finalized_checks(record, meta["candidates"], _l3_valid_turns(meta))):
        return None
    return record


def _reusable_l3_export(path, cache, stage_binding, stage_inputs):
    if not local.artifact(path).is_file():
        return None
    try:
        prior = _read_json(path)
        binding = prior["binding"]
        if (not all(prior.get(key) == value for key, value in stage_inputs.items())
                or not _binding_matches(binding, "l3", stage_binding["judge_model"],
                                        stage_binding["snapshot_manifest_sha256"], binding["run_id"])
                or stage_binding.get("worker_protocol") != binding.get("worker_protocol")
                or binding.get("selection_sha256") != _l3_selection_sha(prior)):
            return None
        for unit_id, meta in prior["ep_meta"].items():
            if meta.get("cached") and _read_l3_checkpoint(cache, binding["snapshot_manifest_sha256"],
                                                           binding["judge_model"], binding["prompt_sha256"],
                                                           unit_id, meta) is None:
                return None
        _read_shards(prior, path.parent)
    except (OSError, KeyError, TypeError, ValueError):
        return None
    return prior


@_serialized_stage
def export_l2_shards(
    snapshot_dir: Path | str,
    output_dir: Path | str,
    *,
    judge_model: str,
    target_workers: int = DEFAULT_TARGET_WORKERS,
    soft_max_bytes: int = DEFAULT_SOFT_MAX_BYTES,
    max_items_per_shard: int = DEFAULT_MAX_ITEMS_PER_SHARD,
    cache_path: Path | str | None = None,
    max_episodes: int | None = None,
    max_decisions: int | None = None,
    session_ids: set[str] | None = None,
    clients: set[str] | None = None,
    limit: int | None = None,
    max_sessions: int | None = DEFAULT_MAX_SESSIONS,
    force_full: bool = False,
    stratified_sample: int | None = None,
    sample_seed: int = 20261127,
    budget_state=None,
) -> dict[str, Any]:
    """Pack uncached L2 windows into byte- and item-bounded worker packets."""
    from .dispatch import guard_import
    guard_import(output_dir, "all")
    if max_items_per_shard < 1 or soft_max_bytes < 1:
        raise ValueError("soft_max_bytes and max_items_per_shard must be positive")
    if max_episodes is not None and max_decisions is not None:
        raise ValueError("--max-episodes and --max-decisions are mutually exclusive")
    if any(limit is not None and limit < 1 for limit in (max_episodes, max_decisions)):
        raise ValueError("L3 sampling limits must be positive")
    odir = local.artifact(output_dir)
    odir.mkdir(mode=0o700, parents=True, exist_ok=True)
    views, _raw_tel, manifest_sha, session_weights, sampling_meta = _load_selected_views(
        snapshot_dir,
        session_ids=session_ids,
        clients=clients,
        limit=limit,
        max_sessions=max_sessions,
        force_full=force_full,
        stratified_sample=stratified_sample,
        sample_seed=sample_seed,
        light=bool(budget_state and budget_state["choice"] == "light"),
    )
    if budget_state:
        from .budget import verify_draw
        verify_draw(budget_state, views, manifest_sha)
        sampling_meta["run_mode"] = budget_state["choice"]
    stage_binding = _binding("l2", judge_model, manifest_sha, uuid.uuid4().hex)
    p_sha = stage_binding["prompt_sha256"]
    cpath = Path(cache_path) if cache_path is not None else (odir / "semantic_cache.sqlite")
    cache = SemanticCache(cpath)

    pending_by_session: dict[str, list[dict[str, Any]]] = {}
    session_meta: dict[str, Any] = {}
    cached_sessions = 0

    try:
        for v in views:
            tkey = v.target_key
            session_items = []
            run_specs = []
            for r_idx, run in enumerate(plan_l2_windows(v)):
                if run["kind"] != "windows":
                    run_specs.append(run)
                    continue
                windows = []
                for w_idx, window in enumerate(run["windows"]):
                    indices = window["indices"]
                    iid = f"{tkey}::r{r_idx}::w{w_idx}"
                    session_items.append({"item_id": iid, "target_key": tkey,
                                          "expected_turn_indices": indices, "prompt": window["prompt"]})
                    windows.append({"item_id": iid, "indices": indices, "request_chars": window["request_chars"]})
                run_specs.append({"kind": "windowed", "windows": windows})
            cache_key = _digest([max_items_per_shard, soft_max_bytes, tkey, run_specs, session_items])
            hit = cache.get(stage_kind="l2", manifest_sha256=manifest_sha, spec_version=L2_SPEC_VERSION,
                            judge_model=judge_model, prompt_sha256=p_sha, target_key=cache_key)
            ok = _valid_cached_l2(hit, v, judge_model, p_sha, manifest_sha, cache_key)
            if ok:
                cached_sessions += 1
            else:
                pending_by_session[tkey] = session_items
            session_meta[tkey] = {"session_key": v.session_key, "total_turns": len(v.turns), "cache_key": cache_key,
                                  "cached": ok, "runs": [] if ok else run_specs, "window_count": len(session_items)}
    finally:
        cache.close()

    shard_manifest = []
    pending_views = [view for view in views if pending_by_session.get(view.target_key)]
    for unit in pack_l2_work_units(pending_views):
        items = [item for view in unit for item in pending_by_session[view.target_key]]
        # The shared planner admits only complete short sessions to groups. Every
        # other window is an independent dispatch, including windows of one long session.
        limit_per_shard = min(max_items_per_shard, L2_BATCH_MAX_SESSIONS) if len(unit) == len(items) else 1
        shard_manifest.extend(_write_shards(odir, items, stage_binding, soft_max_bytes, limit_per_shard,
                                            start=len(shard_manifest)))

    manifest = {
        "created_at": time.time(),
        "binding": stage_binding,
        "soft_max_bytes": soft_max_bytes,
        "max_items_per_shard": max_items_per_shard,
        "suggested_workers": target_workers,
        "max_episodes": None if force_full else max_episodes,
        "max_decisions": (decision_limit(len(views)) if max_decisions is None else max_decisions)
                         if not force_full and max_episodes is None else None,
        "sample_salt": str(sample_seed),
        "snapshot_dir": str(local.checked(snapshot_dir)),
        "snapshot_manifest_sha256": manifest_sha,
        "judge_model": judge_model,
        "prompt_sha256": p_sha,
        "cache_path": str(cpath),
        "total_sessions": len(views),
        "cached_sessions": cached_sessions,
        "total_work_items": sum(map(len, pending_by_session.values())),
        "sampling_meta": sampling_meta,
        "session_weights": session_weights,
        "shards": shard_manifest,
        "session_meta": session_meta,
    }
    _atomic_write_json(odir / "l2_manifest.json", manifest)
    return manifest


def _gui_review_actions(pairs, odir, source, cache, *, max_items, soft_bytes, allow_partial):
    """One bounded review per group, with the same source and removal rules as CLI."""
    batches = pack_reviews(pairs, max_rows=1 if max_items == 1 else REVIEW_MAX_ROWS,
                           max_chars=min(16_000, soft_bytes))
    by_id = {batch_identity(b): b for b in batches}
    sha, model = source["snapshot_manifest_sha256"], source["judge_model"]
    run_id = source["binding"]["run_id"]
    review_binding = _binding("action_review", model, sha, run_id)
    review_binding["inventory_sha256"] = _digest(list(by_id))
    manifest_path = local.artifact(odir / "action_review_manifest.json")
    current = _read_json(manifest_path) if manifest_path.exists() else None
    active = False
    if current is not None and current.get("binding", {}).get("parent_run_id") == run_id:
        existing = current["binding"]
        expected = {**review_binding, "run_id": existing.get("run_id"), "parent_run_id": run_id}
        active = existing == expected

    def cache_key(item_id):
        return dict(stage_kind="host_action_review", manifest_sha256=sha, spec_version=L2_SPEC_VERSION,
                    judge_model=model, prompt_sha256=review_binding["prompt_sha256"], target_key=item_id)

    answers = {}
    for item_id, batch in by_id.items():
        key = cache_key(item_id)
        hit = cache.get(**key)
        if (hit and hit[1].get("verified") == _digest([key, hit[0]]) and not validate_review(hit[0], batch)):
            answers[item_id] = hit[0]
    warm = len(answers)
    pending = [{"item_id": key, "target_key": key, "prompt": review_prompt(batch), "mode": batch[0].mode}
               for key, batch in by_id.items() if key not in answers]
    if pending and (not active or not set(p["item_id"] for p in pending).issubset(current["pending"])):
        review_binding["run_id"] = uuid.uuid4().hex
        review_binding["parent_run_id"] = run_id
        current = {"binding": review_binding, "soft_max_bytes": soft_bytes, "max_items_per_shard": 1,
                   "pending": [p["item_id"] for p in pending]}
        current["shards"] = _write_shards(odir, pending, review_binding, soft_bytes, 1)
        _atomic_write_json(manifest_path, current)
        return {"status": "needs_action_review", "shards": current["shards"], "cached_batches": warm}
    errors = []
    if pending:
        items, results, issues = _read_shards(current, odir)
        if set(items) != set(current["pending"]) or not set(items) <= by_id.keys():
            raise ValueError("Action review inventory changed. Re-export L2.")
        for row in pending:
            uid = row["item_id"]
            if items[uid] != row:
                raise ValueError("Action review inputs differ from decision-time evidence.")
            payload = results.get(uid)
            problems = validate_review(payload, by_id[uid]) if payload is not None else [issues.get(uid, "missing receipt")]
            if problems:
                errors.append({"item_id": uid, "errors": problems})
            else:
                answers[uid] = payload
                key = cache_key(uid)
                cache.put(**key, payload=payload, meta={"verified": _digest([key, payload])})
        if errors and not allow_partial:
            return {"status": "needs_retry", "retry_stage": "action_review", "errors": errors,
                    "retry_shards": _retry_failed(manifest_path, current, errors, items)}
    affected = {item.session for e in errors for item in by_id[e["item_id"]]}
    successful = [(v, row) for v, row in pairs if v.target_key not in affected]
    revised, stats = apply_reviews(successful, [(by_id[k], answer) for k, answer in answers.items()])
    stats.update(batches=len(batches), failed_sessions=len(affected), planned_points=planned_points(batches))
    return revised, stats, errors


@_serialized_stage
def import_l2_and_export_l3(
    snapshot_dir: Path | str,
    output_dir: Path | str,
    *,
    judge_model: str,
    l3_judge_model: str | None = None,
    target_workers: int = DEFAULT_TARGET_WORKERS,
    soft_max_bytes: int | None = None,
    max_items_per_shard: int | None = None,
    allow_partial: bool = False,
    budget_state=None,
) -> dict[str, Any]:
    """Validate L2 subagent outputs, checkpoint valid sessions to SQLite, export retries or L3 shards."""
    from .dispatch import guard_import
    odir = local.artifact(output_dir)
    guard_import(odir, "l2")
    manifest = _read_json(odir / "l2_manifest.json")
    if soft_max_bytes is None:
        soft_max_bytes = manifest["soft_max_bytes"]
    if max_items_per_shard is None:
        max_items_per_shard = manifest.get("max_items_per_shard", 1)
    if max_items_per_shard < 1 or soft_max_bytes < 1:
        raise ValueError("soft_max_bytes and max_items_per_shard must be positive")
    manifest_sha = manifest["snapshot_manifest_sha256"]
    sessions, raw_tel, current_sha = load_snapshot_sessions(snapshot_dir)
    binding = manifest.get("binding", {})
    if not binding or binding != _binding("l2", judge_model, current_sha, binding["run_id"]):
        raise ValueError("L2 manifest does not match the current snapshot, model or worker prompt; re-export L2.")
    l2_sha = binding["prompt_sha256"]
    l3_model = l3_judge_model or judge_model
    l3_binding = _binding("l3", l3_model, current_sha, uuid.uuid4().hex)
    l3_sha = l3_binding["prompt_sha256"]
    orig_items, raw_out, receipt_issues = _read_shards(manifest, odir)

    selected_keys = {tuple(m["session_key"]) for m in manifest["session_meta"].values()}
    evidence = SnapshotEvidence(snapshot_dir)
    owners = index_session_turns(sessions)
    repeated_inputs = index_repeated_inputs(sessions)
    views_by_key = {
        f"{s['client']}:{s['session_id']}": build_session_view(
            sessions,
            s,
            owners_by_event=owners, evidence=evidence, repeated_inputs=repeated_inputs,
            d5_context=_extract_d5_session_context(raw_tel, str(s["client"]), str(s["session_id"])),
        )
        for s in sessions
        if (s.get("client"), s.get("session_id")) in selected_keys
    }

    if budget_state:
        from .budget import verify_draw
        verify_draw(budget_state, list(views_by_key.values()), current_sha)
        choice = budget_state["choice"]
        item = budget_state["quote"]["options"][choice]
        if (manifest.get("max_decisions") != item["l3_decision_limit"]
                or manifest.get("max_episodes") != item["arc_limit"]
                or manifest["sampling_meta"].get("run_mode") != choice
                or manifest.get("sample_salt") != str(budget_state["quote"]["seed"])
                or soft_max_bytes != manifest["soft_max_bytes"]
                or max_items_per_shard != manifest["max_items_per_shard"]):
            raise ValueError("分片配置与已确认预算不一致。")
    cache = SemanticCache(manifest["cache_path"])
    errors: list[dict[str, Any]] = []
    l2_records: list[dict[str, Any]] = []
    total_items = 0
    valid_items = 0

    try:
        for tkey, smeta in manifest["session_meta"].items():
            view = views_by_key[tkey]
            if smeta.get("cached"):
                hit = cache.get(
                    stage_kind="l2",
                    manifest_sha256=manifest_sha,
                    spec_version=L2_SPEC_VERSION,
                    judge_model=judge_model,
                    prompt_sha256=l2_sha,
                    target_key=smeta["cache_key"],
                )
                if _valid_cached_l2(hit, view, judge_model, l2_sha, manifest_sha, smeta["cache_key"]):
                    l2_records.append(hit[0])
                    total_items += smeta.get("window_count", 0)
                    valid_items += smeta.get("window_count", 0)
                    continue
                raise ValueError("L2 checkpoint no longer exists; re-export L2.")

            all_raw_eps: list[dict[str, Any]] = []
            session_ok = True
            for rspec in smeta["runs"]:
                if rspec["kind"] in ("gap", "input_limit"):
                    all_raw_eps.append(rspec["episode"])
                elif rspec["kind"] == "windowed":
                    win_outputs = []
                    for wspec in rspec["windows"]:
                        total_items += 1
                        iid = wspec["item_id"]
                        indices = wspec["indices"]
                        obj = raw_out.get(iid)
                        if not isinstance(obj, dict):
                            errors.append({"item_id": iid, "errors": [receipt_issues.get(iid, "missing output")]})
                            session_ok = False
                            continue
                        errs = validate_l2_window(obj, indices)
                        if errs:
                            errors.append({"item_id": iid, "errors": errs})
                            session_ok = False
                            continue
                        valid_items += 1
                        win_outputs.append((indices, obj["episodes"]))
                    if session_ok:
                        stitched = stitch_window_episodes(win_outputs)
                        for ep in stitched:
                            all_raw_eps.append({**ep, "evidence_status": "scorable"})

            if session_ok:
                final_eps = _attach_episode_metadata(view, all_raw_eps)
                if validate_l2_session(final_eps, len(view.turns)):
                    raise ValueError("Stitched GUI windows failed the full-session coverage check.")
                rec = {
                    "source_blind_spots": view.source_blind_spots,
                    "snapshot_manifest_sha256": manifest_sha,
                    "l2_spec_version": L2_SPEC_VERSION,
                    "session_key": view.session_key,
                    "total_turns": len(view.turns),
                    "judge_model": judge_model,
                    "prompt_sha256": l2_sha,
                    "episodes": final_eps,
                }
                cache.put(
                    stage_kind="l2",
                    manifest_sha256=manifest_sha,
                    spec_version=L2_SPEC_VERSION,
                    judge_model=judge_model,
                    prompt_sha256=l2_sha,
                    target_key=smeta["cache_key"],
                    payload=rec,
                    meta={"execution_mode": "host_subagent", "input_sha256": smeta["cache_key"],
                          "payload_sha256": _digest(rec)},
                )
                l2_records.append(rec)

        if errors and not allow_partial:
            retry_specs = _retry_failed(odir / "l2_manifest.json", manifest, errors, orig_items)
            return {
                "status": "needs_retry",
                "valid_windows": valid_items,
                "total_windows": total_items,
                "complete_sessions": len(l2_records),
                "total_sessions": len(manifest["session_meta"]),
                "errors": errors,
                "retry_shards": retry_specs,
            }

        for record in l2_records:
            weight = manifest["session_weights"][":".join(record["session_key"])]
            record["session_inclusion_probability"] = 1.0 / weight
        pairs = [(views_by_key[":".join(rec["session_key"])], rec) for rec in l2_records]
        reviewed = _gui_review_actions(pairs, odir, manifest, cache, max_items=max_items_per_shard,
                                       soft_bytes=soft_max_bytes, allow_partial=allow_partial)
        if isinstance(reviewed, dict):
            return reviewed
        pairs, review_stats, review_errors = reviewed
        errors.extend(review_errors)
        l2_records = [record for _, record in pairs]
        # Persist only the reviewed inventory used to draw L3. The independent
        # L2 cache still holds original proposals for verification and restart.
        _atomic_write_jsonl(odir / "l2_episodes.jsonl", l2_records)

        l3_manifest_path = odir / "l3_manifest.json"
        stage_inputs = {"l2_run_id": binding["run_id"], "l2_records_sha256": _digest(l2_records),
                        "l2_sampling_sha256": _l2_sampling_sha(manifest), "l2_failures": errors,
                        "soft_max_bytes": soft_max_bytes, "max_items_per_shard": max_items_per_shard,
                        "suggested_workers": target_workers}
        prior = _reusable_l3_export(l3_manifest_path, cache, l3_binding, stage_inputs)
        if prior is not None:
            return prior

        selected = [s for s in sessions if (s.get("client"), s.get("session_id")) in selected_keys]
        leads = method_change_keys(selected) | d5_cue_keys(selected, raw_tel, repeated_inputs)
        review_stats["design_coverage"] = design_coverage(pairs, leads)

        l3_items: list[dict[str, Any]] = []
        ep_meta: dict[str, Any] = {}
        cached_episodes = 0
        input_limited = 0

        sample_options = {"salt": manifest["sample_salt"], "session_weights": manifest["session_weights"]}
        by_decision = manifest.get("max_decisions") is not None
        if by_decision:
            version = manifest["sampling_meta"].get("sampling_design_version")
            if version == SAMPLING_DESIGN_VERSION:
                first = SamplingPlan(selected, manifest["session_weights"], manifest["sampling_meta"])
                plan = plan_decision_sample(pairs, max_decisions=manifest["max_decisions"],
                                            salt=manifest["sample_salt"], session_plan=first)
            elif version == 6:
                plan = plan_decision_sample_v6(pairs, max_decisions=manifest["max_decisions"], **sample_options)
            else:
                raise ValueError("Unsupported sampling design in L2 manifest; re-export L2.")
        else:
            plan = plan_episode_sample(pairs, max_episodes=manifest["max_episodes"], **sample_options)
        for view, ep, unit_id, cutoff, cands in _selected_l3_units(pairs, plan, by_decision=by_decision):
            meta = {"target_key": view.target_key, "session_key": view.session_key}
            if cutoff is not None:
                meta.update(source_ep_uid=ep["ep_uid"], decision_cutoff=cutoff)
            try:
                group_items = _l3_items(view, ep, cands, unit_id)
            except L3InputTooLarge:
                # This remains a selected, failed unit. Do not reallocate its
                # seat, export a truncated request or retry an impossible job.
                ep_meta[unit_id] = {**meta, "input_limit": True}
                input_limited += 1
                continue
            ckey = _digest([max_items_per_shard, soft_max_bytes, unit_id, group_items])
            by_cutoff = dict(group_candidates_by_decision(ep, cands))
            groups = {it["item_id"]: {"candidates": it["candidates"], "valid_turns": it["valid_turns"],
                                      "id_map": _packet_ids(by_cutoff[it["decision_turn"]])}
                      for it in group_items}
            meta.update(cache_key=ckey, candidates=cands, groups=groups)
            ok = _read_l3_checkpoint(cache, manifest_sha, l3_model, l3_sha, unit_id, meta) is not None
            meta["cached"] = ok
            ep_meta[unit_id] = meta
            if ok:
                cached_episodes += 1
            else:
                l3_items.extend(group_items)
    finally:
        cache.close()

    failed_keys = selected_keys - {tuple(rec["session_key"]) for rec in l2_records}
    l3_manifest = {
        "status": "ready_for_l3",
        "binding": l3_binding,
        **stage_inputs,
        "failed_l2_sessions": [list(key) for key in sorted(failed_keys)],
        "l2_planned_sessions": len(selected_keys),
        "created_at": time.time(),
        "snapshot_manifest_sha256": manifest_sha,
        "l2_judge_model": judge_model,
        "l3_judge_model": l3_model,
        "prompt_sha256": l3_sha,
        "cache_path": manifest["cache_path"],
        "valid_windows": valid_items,
        "total_windows": total_items,
        "complete_sessions": len(l2_records),
        "total_episodes": sum(len(rec["episodes"]) for rec in l2_records),
        "cached_episodes": cached_episodes,
        "scorable_uncached_episodes": len(ep_meta) - cached_episodes - input_limited,
        "input_limit_episodes": input_limited,
        "decision_work_items": len(l3_items),
        "sampling_meta": {**manifest["sampling_meta"], "episodes": plan.metadata,
                          "action_review": review_stats, "weighted": bool(manifest["sampling_meta"].get("session_weighted") or plan.metadata["weighted"])},
        "episode_weights": plan.episode_weights,
        "ep_meta": ep_meta,
    }
    l3_binding["selection_sha256"] = _l3_selection_sha(l3_manifest)
    batches = _plan_shards(odir, l3_items, l3_binding, soft_max_bytes, max_items_per_shard)
    if budget_state:
        from .run_usage import revise
        chars = sum(len(_l3_shard_prompt(group)) + sum(len(it["prompt"]) for it in group)
                    for _, _, group in batches)
        l3_manifest["budget_update"] = revise(odir, budget_state, len(l3_items), chars, host_shards=len(batches))
    l3_manifest["shards"] = [_write_shard(folder, name, group, l3_binding, soft_max_bytes)
                             for folder, name, group in batches]
    _atomic_write_json(l3_manifest_path, l3_manifest)
    return l3_manifest


@_serialized_stage
def import_l3_and_score(
    snapshot_dir: Path | str,
    output_dir: Path | str,
    *,
    judge_model: str | None = None,
    host_harness: str = "gui_agent",
    execution_mode: str = "host_subagent",
    allow_partial: bool = False,
    install_id_enabled: bool = True,
) -> dict[str, Any]:
    """Validate L3 outputs, checkpoint to SQLite, aggregate scores, render report & privacy-audited submission."""
    from .dispatch import guard_import, mark_complete
    odir = local.artifact(output_dir)
    guard_import(odir, "l3")
    with local.open_read(odir / "l2_episodes.jsonl", encoding="utf-8") as fh:
        l2_records = [json.loads(l) for l in fh if l.strip()]
    l3_manifest = _read_json(odir / "l3_manifest.json")
    manifest_sha = l3_manifest["snapshot_manifest_sha256"]
    l2_model = l3_manifest["l2_judge_model"]
    l3_model = judge_model or l3_manifest["l3_judge_model"]
    _, raw_tel, current_sha = load_snapshot_sessions(snapshot_dir)
    binding = l3_manifest.get("binding", {})
    active_l2 = _read_json(odir / "l2_manifest.json")
    if (not binding or not _binding_matches(binding, "l3", l3_model, current_sha, binding["run_id"])
            or active_l2.get("binding") != _binding("l2", l2_model, current_sha, l3_manifest["l2_run_id"])
            or _digest(l2_records) != l3_manifest["l2_records_sha256"]
            or ("selection_sha256" in binding and (binding["selection_sha256"] != _l3_selection_sha(l3_manifest)
                or l3_manifest["l2_sampling_sha256"] != _l2_sampling_sha(active_l2)))):
        raise ValueError("L3 manifest does not match the active L2 run, inputs, model or prompt; re-export L3.")
    l3_sha = binding["prompt_sha256"]
    orig_items, raw_out, receipt_issues = _read_shards(l3_manifest, odir)
    ep_meta = l3_manifest["ep_meta"]
    cache = SemanticCache(l3_manifest["cache_path"])
    errors: list[dict[str, Any]] = []
    valid_eps = 0
    total_eps = len(ep_meta)
    l3_records: list[dict[str, Any]] = []
    units_by_ep: dict[str, list[tuple[str, dict]]] = {}
    for unit_id, meta in ep_meta.items():
        units_by_ep.setdefault(meta.get("source_ep_uid", unit_id), []).append((unit_id, meta))
    try:
        for rec in l2_records:
            ep_judgements = []
            for ep in rec["episodes"]:
                for unit_id, meta in units_by_ep.get(ep["ep_uid"], ()):
                    if meta.get("input_limit"):
                        continue
                    point = "decision_cutoff" in meta
                    if meta.get("cached") or point:
                        hit = _read_l3_checkpoint(cache, manifest_sha, l3_model, l3_sha, unit_id, meta)
                        if hit is not None:
                            ep_judgements.append(hit)
                            valid_eps += 1
                            continue
                        if meta.get("cached"):
                            raise ValueError("L3 checkpoint missing or invalid; re-export L3.")

                    checks = []
                    unit_ok = True
                    for iid, group in meta["groups"].items():
                        obj = raw_out.get(iid)
                        if not isinstance(obj, dict):
                            errs = [receipt_issues.get(iid, "missing output")]
                        else:
                            if binding.get("worker_protocol") == _L3_WORKER_PROTOCOL:
                                obj = hydrate_l3_response(obj, group["candidates"])
                            errs = validate_l3_output(obj, group["candidates"], set(group["valid_turns"]))
                        if errs:
                            errors.append({"item_id": iid, "ep_uid": unit_id, "errors": errs})
                            unit_ok = False
                        else:
                            checks.extend(_restore_packet_ids(obj["checks"], group["id_map"]))
                    if not unit_ok:
                        continue
                    finalize_options = {"canonical_candidates": meta["candidates"], "judge_model": l3_model, "p_sha": l3_sha}
                    if point:
                        ep_j = finalize_decision_judgement(ep, meta["decision_cutoff"], checks, **finalize_options)
                    else:
                        ep_j = _finalize_episode_judgement(ep, checks, **finalize_options)
                    final_errors = validate_finalized_checks(ep_j, meta["candidates"], _l3_valid_turns(meta))
                    if final_errors:
                        raise ValueError(f"Inconsistent finalized L3 judgement: {final_errors}")
                    valid_eps += 1
                    cache.put(**_l3_cache_key(manifest_sha, l3_model, l3_sha, meta), payload=ep_j,
                              meta={"execution_mode": execution_mode})
                    ep_judgements.append(ep_j)

            l3_records.append(
                {
                    "snapshot_manifest_sha256": manifest_sha,
                    "l3_rubric_version": L3_RUBRIC_VERSION,
                    "session_key": rec["session_key"],
                    "judge_model": l3_model,
                    "prompt_sha256": l3_sha,
                    "source_blind_spots": rec["source_blind_spots"],
                    "episodes": ep_judgements,
                }
            )
    finally:
        cache.close()

    if errors and not allow_partial:
        retry_specs = _retry_failed(odir / "l3_manifest.json", l3_manifest, errors, orig_items)
        return {
            "status": "needs_retry",
            "valid_episodes": valid_eps,
            "total_episodes": total_eps,
            "errors": errors,
            "retry_shards": retry_specs,
        }

    for rec in l3_records:
        session_weight = active_l2["session_weights"][":".join(rec["session_key"])]
        for ep in rec["episodes"]:
            weight = l3_manifest["episode_weights"][ep["ep_uid"]]
            ep["inclusion_weight"] = weight
            ep["session_inclusion_probability"] = 1.0 / session_weight
            ep["conditional_inclusion_probability"] = session_weight / weight
    _atomic_write_jsonl(odir / "l3_judgements.jsonl", l3_records)

    # Attach canary calibration metadata if present
    canary_path = odir / "canary" / "canary_result.json"
    routing_meta: dict[str, Any] = {
        "host_harness": host_harness,
        "execution_mode": execution_mode,
        "l2_model": l2_model,
        "l3_model": l3_model,
        "calibration_status": "skipped",
    }
    canary_manifest_path = odir / "canary" / "manifest.json"
    if local.artifact(canary_path).is_file() and local.artifact(canary_manifest_path).is_file():
        cdata = json.loads(canary_path.read_text(encoding="utf-8"))
        expected_prompt = {"l2": _gui_prompt_sha("l2"), "l3": l3_sha}
        canary_manifest = _read_json(canary_manifest_path)
        if (cdata.get("run_id") and cdata["run_id"] == canary_manifest.get("run_id")
                and cdata.get("judge_model") == l2_model == l3_model and cdata.get("prompt_sha256") == expected_prompt
                and cdata.get("canary_sha256") == load_canary_suite()[1]):
            routing_meta["calibration_status"] = cdata.get("calibration_status", "uncalibrated")
            routing_meta["l2_canary"] = cdata.get("l2_canary")
            routing_meta["l3_canary"] = cdata.get("l3_canary")


    m_summary = {}
    if raw_tel:
        m1 = raw_tel.get("M1") or {}
        m_summary = {
            "active_days": m1.get("active_days"),
            "sessions_total": (m1.get("session_counts") or {}).get("all_human_sessions_count"),
            "human_turns_total": m1.get("total_human_turns"),
            "priced_subtotal_usd": m1.get("priced_subtotal_usd"),
        }

    sampling_meta = l3_manifest["sampling_meta"]
    sampling_meta["completed_sessions"] = len(l2_records)
    sampling_meta["episodes"]["completed_episodes"] = valid_eps
    capture_degraded_override = None
    if isinstance(sampling_meta, dict):
        full_gap = (sampling_meta.get("full_snapshot_gap_stats") or {}).get("gap_ratio")
        if isinstance(full_gap, (int, float)):
            capture_degraded_override = full_gap > CAPTURE_DEGRADED_GAP_RATIO

    failed_l2 = l3_manifest["failed_l2_sessions"]
    errors.extend({"ep_uid": uid, "errors": ["L3 input exceeds the complete packet limit"]}
                  for uid, meta in ep_meta.items() if meta.get("input_limit"))
    failed_l3 = {error["ep_uid"] for error in errors}
    failed_keys = {tuple(key) for key in failed_l2}
    failed_keys.update(tuple(ep_meta[eid]["session_key"]) for eid in failed_l3)
    affected_keys = failed_keys | {tuple(rec["session_key"]) for rec in l2_records
                                   if any(ep.get("evidence_status") == "unscorable_input_limit" for ep in rec["episodes"])}
    planned_sessions = l3_manifest["l2_planned_sessions"]
    execution = {
        "l2_requested_sessions": planned_sessions,
        "l2_completed_sessions": len(l2_records),
        "l2_failed_sessions": len(failed_l2),
        "l2_failure_ratio": len(failed_l2) / planned_sessions if planned_sessions else 0.0,
        "l2_planned_windows": l3_manifest["total_windows"],
        "l2_completed_windows": l3_manifest["valid_windows"],
        "l3_selected_episodes": total_eps,
        "l3_completed_episodes": valid_eps,
        "l3_failed_episodes": len(failed_l3),
        "l3_execution_gap_ratio": len(failed_l3) / total_eps if total_eps else 0.0,
        "affected_sessions": len(affected_keys),
        "gap_ratio": len(affected_keys) / planned_sessions if planned_sessions else 0.0,
    }
    report = aggregate_scores(
        l2_records,
        l3_records,
        manifest_sha256=manifest_sha,
        judge_model=l3_model,
        l2_model=l2_model,
        l3_model=l3_model,
        routing_meta=routing_meta,
        capture_degraded_override=capture_degraded_override,
        m_summary=m_summary,
        episode_weights=l3_manifest["episode_weights"],
        sampling_meta=sampling_meta,
        execution_meta=execution,
    )
    report["failed_sessions"] = [{"session_key": list(key), "stage": "l2", "error": "unresolved L2 windows"}
                                 for key in failed_l2]
    report["failed_episodes"] = [{"session_key": ep_meta[uid]["session_key"], "ep_uid": uid,
                                  "error": ("L3 input exceeds the complete packet limit" if ep_meta[uid].get("input_limit")
                                            else "unresolved L3 decision groups"),
                                  **{key: ep_meta[uid][key] for key in ("source_ep_uid", "decision_cutoff") if key in ep_meta[uid]}}
                                 for uid in sorted(failed_l3)]
    report["failed_items"] = {"l2": l3_manifest["l2_failures"], "l3": errors}
    report["execution_status"] = "partial" if affected_keys else "completed"
    _atomic_write_json(odir / "score_report.json", report)
    profile_md = render_profile_markdown(report)
    _atomic_replace_text(odir / "profile_v1.md", redact_text(profile_md))

    submission_payload, submission_path = build_and_save_submission(
        odir,
        snapshot_dir=snapshot_dir,
        execution_mode=execution_mode,
        host_harness=host_harness,
        install_id_enabled=install_id_enabled,
    )
    mark_complete(odir, l3_manifest, report["execution_status"])

    return {
        "status": report["execution_status"],
        "execution_coverage": execution,
        "valid_episodes": valid_eps,
        "total_episodes": total_eps,
        "score_report_path": str(odir / "score_report.json"),
        "profile_md_path": str(odir / "profile_v1.md"),
        "anonymous_submission_path": str(submission_path),
        "submission_preview": render_submission_preview(submission_payload, file_path=submission_path),
        "composite": report["composite"],
        "dimensions": {d: report["dimensions"][d]["raw_score_pct"] for d in ("D1", "D2", "D3", "D4", "D5")},
    }
