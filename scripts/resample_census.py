#!/usr/bin/env python3
"""Verify a completed local census, then replay the frozen decisions offline.

The acceptance run always uses 1,000 seeds and the shipping sample caps. No
model, upload, history discovery or persisted semantic cache is invoked.
"""
from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import dataclass
from functools import lru_cache
import hashlib
import json
import math
from pathlib import Path
from statistics import mean, median, pstdev
import sys
import tempfile
import time

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pipeline import local_paths as local
from semantic import L2_SPEC_VERSION, L3_RUBRIC_VERSION, SCORING_VERSION
from semantic.context_builder import (
    SessionView, SnapshotEvidence, build_session_view, index_session_turns, load_snapshot_sessions,
)
from semantic.l2_segmenter import valid_l2_episodes
from semantic.l3_judge import _prepare_decision_input, _rubric_chars, decision_point_id, group_candidates_by_decision
from semantic.pipeline import _extract_d5_session_context
from semantic.repeated_inputs import d5_cue_keys, index_repeated_inputs
from semantic.sampler import (
    DEFAULT_MAX_SESSIONS, SAMPLING_DESIGN_VERSION, _MethodIndex,
    _index_methods, compute_snapshot_gap_stats, is_scorable_session, plan_decision_sample, plan_semantic_sample,
    plan_decision_sample_v6, plan_semantic_sample_v6,
)
from semantic.sampling_candidate import budgets
from semantic.schemas import DIMENSIONS, validate_finalized_checks
from semantic.scoring import aggregate_scores

REPEATS = 1000
CONTROL_DESIGN = 6
CONTROL_LIMITS = (140, 555)
_DEFAULT = object()  # None explicitly removes the point cap for a census.
MARGINS = {"total": 3, **dict.fromkeys(DIMENSIONS, 7)}
BUCKETS = ("checks", "not_triggered", "excluded_model_only")
VERSIONS = {"l2_spec_version": L2_SPEC_VERSION, "l3_rubric_version": L3_RUBRIC_VERSION,
            "scoring_version": SCORING_VERSION}


class InvalidCensus(ValueError):
    """Errors must not copy original text, decision labels or identifiers."""


def _require(ok, message):
    if not ok:
        raise InvalidCensus(message)


def _scores(report):
    return {"total": report["composite"]["final_score_pct"],
            **{k: report["dimensions"][k]["raw_score_pct"] for k in DIMENSIONS}}


def _session_key(row):
    key = row["session_key"]
    _require(isinstance(key, list) and len(key) == 2 and all(isinstance(x, str) and x for x in key),
             "Invalid session key")
    return ":".join(key)


def _unique(rows, field):
    index = {field(row): row for row in rows}
    _require(len(index) == len(rows), "Duplicate session or scoring unit")
    return index


def _verify_report(report, sessions, n_sessions, digest):
    _require(report["snapshot_manifest_sha256"] == digest, "Snapshot fingerprint differs from census")
    _require(all(report[k] == v for k, v in VERSIONS.items()), "Incompatible scoring or rubric version")
    meta = report["sampling"]
    scored = meta["episodes"]
    coverage = report["coverage"]
    execution = coverage["execution"]
    source_design = meta["sampling_design_version"]
    _require(type(source_design) is int and source_design in (CONTROL_DESIGN, 7, SAMPLING_DESIGN_VERSION),
             "Incompatible sampling design")
    _require(meta["filtered_run"] is False and meta["policy"] == "full_scorable"
             and meta["total_snapshot_sessions"] == meta["total_input_sessions"] == len(sessions)
             and meta["total_scorable_sessions"] == meta["sampled_sessions"] == meta["completed_sessions"]
             == coverage["sessions_evaluated"] == execution["l2_requested_sessions"]
             == execution["l2_completed_sessions"] == n_sessions > 0, "Census must include all readable sessions")
    _require(meta["full_snapshot_gap_stats"] == compute_snapshot_gap_stats(sessions),
             "Physical source coverage has changed")
    _require(scored["unit"] in ("work_arc", "decision_point")
             and scored["policy"] == "full_eligible_episodes" and not meta["weighted"]
             and scored["eligible_episodes"] == scored["selected_episodes"] == scored["completed_episodes"]
             == execution["l3_selected_episodes"] == execution["l3_completed_episodes"] > 0,
             "Census must include every eligible L3 unit")
    _require(report["execution_status"] == "completed" and not report["failed_sessions"]
             and not report["failed_episodes"] and not coverage["capture_degraded"]
             and not coverage["execution_degraded"] and not coverage["input_limit_turns"]
             and not execution["l2_failed_sessions"] and not execution["l3_failed_episodes"]
             and not execution["affected_sessions"] and not meta["action_review"]["failed_sessions"],
             "Incomplete execution, unscorable input or degraded capture")
    review = meta["action_review"]
    _require(review["planned_points"] == review["reviewed_points"], "Incomplete L2 review")
    _require(all(value is not None for value in _scores(report).values()),
             "All baseline dimension scores and the total must be reportable")


def _verify_unit(record, candidates, visible):
    _require(all(type(record[key]) in (float, int) and record[key] == 1
                 for key in ("inclusion_weight", "session_inclusion_probability", "conditional_inclusion_probability")),
             "Non-unit weights in full census")
    _require(record["l3_rubric_version"] == L3_RUBRIC_VERSION
             and not validate_finalized_checks(record, candidates, visible),
             "Missing, duplicate, invalid or misrouted L3 judgement")


def _split(view, l2, l3, unit, lengths):
    """Verify the bijection and split work arcs by L2 decision cutoff, never by cited evidence."""
    supplied = _unique(l3["episodes"], lambda ep: ep["ep_uid"])
    points = {}
    for ep in l2["episodes"]:
        uid = ep["ep_uid"]
        candidates = ep["candidate_checks"]
        if not candidates:
            continue
        visible = {}
        groups = group_candidates_by_decision(ep, candidates)
        for cutoff, group in groups:
            point = decision_point_id(uid, cutoff)
            routing, prompt, turns = _prepare_decision_input(view, ep, group)
            lengths[point] = len(prompt) + _rubric_chars(frozenset(c["check_id"] for c in routing))
            visible.update({c["candidate_id"]: turns for c in group})
            if unit == "decision_point":
                entry = supplied.pop(point, None)
                _require(entry and entry["source_ep_uid"] == uid and entry["decision_cutoff"] == cutoff,
                         "Missing or misplaced decision point")
                _verify_unit(entry, group, turns)
                points[point] = entry
        if unit == "work_arc":
            arc = supplied.pop(uid, None)
            _require(arc and "decision_cutoff" not in arc, "Missing or misplaced work arc")
            _verify_unit(arc, candidates, visible)
            by_id = {c["candidate_id"]: (bucket, c) for bucket in BUCKETS for c in arc[bucket]}
            for cutoff, group in groups:
                point = decision_point_id(uid, cutoff)
                entry = {"ep_uid": point, **{bucket: [] for bucket in BUCKETS}}
                for candidate in group:
                    bucket, check = by_id[candidate["candidate_id"]]
                    entry[bucket].append(check)
                points[point] = entry
    _require(not supplied, "Unexpected L3 scoring unit")
    return points


@dataclass
class Census:
    sessions: list[dict]
    telemetry: dict
    cues: set[str]
    methods: _MethodIndex
    pairs: dict[str, tuple[SessionView, dict]]
    candidates: dict[str, list[dict]]
    points: dict[str, dict]
    baseline: dict
    coverage: dict
    hashes: dict
    input_lengths: dict[str, int] | None = None


def _same_scores(report, computed):
    _require(all(computed[k] == report[k] for k in ("composite", "dimensions", "checks")),
             "Recomputed scores or counts differ from the recorded census")
    _require(all(computed["coverage"][k] == report["coverage"][k]
                 for k in ("total_turns", "scorable_turns", "unscorable_evidence_gap_turns",
                           "excluded_model_only_checks", "episode_stage_counts")),
             "Coverage does not match the full record set")


def load_census(snapshot: Path, eval_dir: Path) -> Census:
    """Validate all inputs before drawing seed 0. Read-only and bound to this snapshot."""
    hashes = {}

    def read(name):
        with local.open_read(eval_dir / name, "rb") as stream:
            raw = stream.read()
        hashes[name] = hashlib.sha256(raw).hexdigest()
        if name.endswith(".jsonl"):
            return [json.loads(line) for line in raw.splitlines() if line.strip()]
        return json.loads(raw)

    report = read("score_report.json")
    sessions, telemetry, digest = load_snapshot_sessions(snapshot)
    hashes["snapshot"] = digest
    eligible = [row for row in sessions if is_scorable_session(row)[0]]
    _verify_report(report, sessions, len(eligible), digest)
    l2 = _unique(read("l2_episodes.jsonl"), _session_key)
    l3 = _unique(read("l3_judgements.jsonl"), _session_key)
    methods = _index_methods(eligible, telemetry)
    _require(len(methods.population) == len(eligible) and l2.keys() == l3.keys() == methods.population,
             "Census sessions do not match the readable population")
    repeated = index_repeated_inputs(sessions)
    cues = d5_cue_keys(sessions, telemetry, repeated)
    owners = index_session_turns(sessions)
    evidence = SnapshotEvidence(snapshot)
    unit = report["sampling"]["episodes"]["unit"]
    pairs, candidates, points, lengths = {}, {}, {}, {}
    for session in eligible:
        view = build_session_view(
            sessions, session, owners_by_event=owners, repeated_inputs=repeated, evidence=evidence,
            d5_context=_extract_d5_session_context(telemetry, session["client"], session["session_id"]),
        )
        key = view.target_key
        arcs, grades = l2[key], l3[key]
        _require(arcs["snapshot_manifest_sha256"] == grades["snapshot_manifest_sha256"] == digest
                 and arcs["session_key"] == grades["session_key"] == view.session_key
                 and arcs["l2_spec_version"] == L2_SPEC_VERSION and grades["l3_rubric_version"] == L3_RUBRIC_VERSION
                 and arcs["session_inclusion_probability"] == 1 and arcs["total_turns"] == len(view.turns),
                 "Unbound census sessions, non-unit weights or inconsistent versions")
        _require(valid_l2_episodes(view, arcs["episodes"])
                 and all(ep["evidence_status"] != "unscorable_input_limit" and not ep.get("deferred_events")
                         for ep in arcs["episodes"]),
                 "L2 inventory does not match the submission-time view")
        for arc in arcs["episodes"]:
            uid = arc["ep_uid"]
            _require(uid not in candidates, "Duplicate arc identity")
            candidates[uid] = arc["candidate_checks"]
        points.update(_split(view, arcs, grades, unit, lengths))
        # Per-draw planning uses only the verified candidate inventory and session identity.
        pairs[key] = (SessionView(view.client, view.session_id, []), arcs)

    count = sum(len(row["episodes"]) for row in l3.values())
    _require(count == report["sampling"]["episodes"]["completed_episodes"], "Mismatched L3 unit count")
    _same_scores(report, aggregate_scores(list(l2.values()), list(l3.values()), sampling_meta=report["sampling"]))
    coverage = {
        "source_sampling_design_version": report["sampling"]["sampling_design_version"],
        "sessions": len(sessions), "readable_sessions": len(pairs),
        "sessions_without_candidates": sum(not any(ep["candidate_checks"] for ep in r["episodes"])
                                           for r in l2.values()),
        "source_turns": report["sampling"]["full_snapshot_gap_stats"]["total_turns"],
        "source_gap_turns": report["sampling"]["full_snapshot_gap_stats"]["gap_turns"],
        "write_sessions": len(methods.changes), "d5_cue_sessions": len(methods.population & cues),
        "d4_check_counts": {k: report["checks"][k]["n"] for k in DIMENSIONS["D4"]["checks"]},
        "original_unit": unit, "original_units": count, "decision_points": len(points),
        "candidates": sum(map(len, candidates.values())), "valid_checks": report["composite"]["total_valid_checks"],
        "excluded_model_only": sum(len(ep["excluded_model_only"]) for ep in points.values()),
        "not_triggered": sum(len(ep["not_triggered"]) for ep in points.values()),
    }
    _require(coverage["candidates"] == sum(coverage[k] for k in ("valid_checks", "excluded_model_only", "not_triggered")),
             "Candidate counts do not reconcile")
    frame = Census(sessions, telemetry, cues, methods, pairs, candidates, points, _scores(report), coverage, hashes, lengths)
    # A second census through the resampling representation must reconcile even
    # when the original evaluation grouped several decision packets per arc.
    check, _, _ = replay(frame, "census", sessions=None, decisions=None)
    _same_scores(report, check)
    return frame


def replay(frame: Census, seed: str, *, sessions=DEFAULT_MAX_SESSIONS, decisions=_DEFAULT, light=False):
    """Run the production sampler, including its dynamic default when no L3 limit is supplied."""
    return _replay(frame, seed, sessions, decisions, control=False, light=light)


def replay_v6(frame: Census, seed: str):
    """Fixed historic control. Never infer the algorithm from the source census version."""
    return _replay(frame, seed, *CONTROL_LIMITS, control=True)


def _replay(frame, seed, sessions, decisions, *, control, light=False):
    sample_sessions = plan_semantic_sample_v6 if control else plan_semantic_sample
    first = sample_sessions(frame.sessions, max_sessions=sessions, salt=seed, light=light,
                            d5_cues=frame.cues, raw_telemetry=frame.telemetry, _method_index=frame.methods)
    pairs = [frame.pairs[f"{s['client']}:{s['session_id']}"] for s in first.selected_sessions]
    options = {"salt": seed, "_verified_candidates": frame.candidates}
    if decisions is not _DEFAULT:
        options["max_decisions"] = decisions
    if control:
        second = plan_decision_sample_v6(pairs, session_weights=first.session_weights, **options)
    else:
        second = plan_decision_sample(pairs, session_plan=first, _input_lengths=frame.input_lengths, **options)
    rows = []
    for view, record in pairs:
        selected = [frame.points[decision_point_id(ep["ep_uid"], cutoff)]
                    for ep in record["episodes"]
                    for cutoff in sorted(second.selected_points.get(ep["ep_uid"], ()))]
        rows.append({"session_key": view.session_key, "episodes": selected})
    report = aggregate_scores([r for _, r in pairs], rows, episode_weights=second.episode_weights,
                              sampling_meta={"full_snapshot_gap_stats": first.metadata["full_snapshot_gap_stats"]})
    return report, first, second


def classify(baseline, observed):
    # Both values are official, two-decimal scores. Equality at either margin passes.
    errors = {k: None if observed[k] is None else
              (round(observed[k] * 100) - round(baseline[k] * 100)) / 100 for k in MARGINS}
    passed = {k: delta is not None and abs(delta) <= MARGINS[k] for k, delta in errors.items()}
    return errors, passed


def draw(frame, seed):
    report, first, second = replay(frame, seed)
    scores = _scores(report)
    errors, passed = classify(frame.baseline, scores)
    return {
        "seed": seed, "sessions": len(first.session_weights), "points": len(second.selected_ids),
        "write_sessions": first.metadata["method_material"]["selected_write_sessions"],
        "valid_checks": report["composite"]["total_valid_checks"],
        "d4_check_counts": {k: report["checks"][k]["n"] for k in DIMENSIONS["D4"]["checks"]},
        "effective_n": {k: round(d["effective_n"], 4) for k, d in report["dimensions"].items()},
        "scores": scores, "error_pp": errors, "passed": passed, "joint_pass": all(passed.values()),
    }


@lru_cache(maxsize=64)
def _lower(successes, n, alpha):
    """Exact Clopper–Pearson lower endpoint via inversion of the binomial upper tail."""
    if successes == 0:
        return 0.0
    if successes == n:
        return alpha ** (1 / n)
    logs = [(i, math.lgamma(n + 1) - math.lgamma(i + 1) - math.lgamma(n - i + 1))
            for i in range(successes, n + 1)]
    low, high = 0.0, 1.0
    for _ in range(60):
        p = (low + high) / 2
        tail = math.fsum(math.exp(c + i * math.log(p) + (n - i) * math.log1p(-p)) for i, c in logs)
        if tail < alpha:
            low = p
        else:
            high = p
    return (low + high) / 2


def confidence(successes, n):
    if not 0 <= successes <= n or n <= 0:
        raise ValueError("Invalid binomial counts")
    return {"successes": successes, "trials": n, "proportion": successes / n,
            "one_sided_lower_95": _lower(successes, n, 0.05),
            "two_sided_95": [_lower(successes, n, 0.025), 1 - _lower(n - successes, n, 0.025)]}


def minimum_passes(n):
    """P(X >= k | p=.95) <= .05; count entirely with integers, without rounding confidence limits."""
    limit = 20 ** (n - 1)
    tail = 0
    for successes in range(n, -1, -1):
        tail += math.comb(n, successes) * 19 ** successes
        if tail > limit:
            return successes + 1
    return 0


def _distribution(rows, name):
    valid = [r for r in rows if r["scores"][name] is not None]
    scores = [r["scores"][name] for r in valid]
    delta = [r["error_pp"][name] for r in valid]
    absolute = sorted(map(abs, delta))
    result = confidence(sum(r["passed"][name] for r in rows), len(rows))
    result.update(missing=len(rows)-len(valid), tolerance_pp=MARGINS[name])
    if valid:
        result.update(min=min(scores), median=median(scores), max=max(scores), mean=mean(scores), sd=pstdev(scores),
                      mean_error_pp=mean(delta), mean_abs_error_pp=mean(absolute),
                      p95_abs_error_pp=absolute[math.ceil(0.95 * len(absolute))-1], max_abs_error_pp=max(absolute))
    return result


def summarize(frame, rows):
    _require([row["seed"] for row in rows] == list(map(str, range(REPEATS))), "Seed schedule changed or incomplete")
    joint = confidence(sum(row["joint_pass"] for row in rows), REPEATS)
    threshold = minimum_passes(REPEATS)
    joint.update(minimum_successes=threshold, accepted=joint["successes"] >= threshold)
    support = Counter()
    for row in rows:
        direction, delegation = (bool(row["d4_check_counts"][cid]) for cid in DIMENSIONS["D4"]["checks"])
        support[{(True, True): "both", (True, False): "direction_only", (False, True): "delegation_only",
                 (False, False): "neither"}[direction, delegation]] += 1
    session_limit, point_limit = budgets(frame.coverage["readable_sessions"])
    return {"versions": {**VERSIONS, "sampling_design_version": SAMPLING_DESIGN_VERSION},
            "session_limit": session_limit, "point_limit": point_limit,
            "seeds": {"first": "0", "last": str(REPEATS-1)}, "input_sha256": frame.hashes,
            "census": frame.coverage, "baseline": frame.baseline, "joint": joint,
            "d4_coverage": {k: support[k] for k in ("both", "direction_only", "delegation_only", "neither")},
            "metrics": {k: _distribution(rows, k) for k in MARGINS},
            "failure_patterns": dict(Counter(",".join(k for k in MARGINS if not row["passed"][k])
                                             for row in rows if not row["joint_pass"]))}


def render_summary(summary):
    j, c = summary["joint"], summary["census"]
    result = "通过" if j["accepted"] else "未通过"
    lines = [
        "# 全量基准与抽样稳定性",
        "",
        f"**{result}。** 总分和五维同时达标 {j['successes']}/{j['trials']} 次（{j['proportion']:.2%}）。"
        f"联合通过率的单侧 95% 精确置信下限为 {j['one_sided_lower_95']:.4%}。"
        f"双侧 95% 精确置信区间为 {j['two_sided_95'][0]:.4%} 至 {j['two_sided_95'][1]:.4%}。",
        "",
        f"原始全评记录的抽样口径为 {c['source_sampling_design_version']}，"
        f"本次回抽使用口径 {summary['versions']['sampling_design_version']}。"
        f"快照共 {c['sessions']} 场，其中 {c['readable_sessions']} 场可读。"
        f"可读但没有候选的 {c['sessions_without_candidates']} 场仍在抽样总体里。"
        f"原始 {c['source_turns']} 轮有 {c['source_gap_turns']} 轮缺少证据。"
        f"全评含 {c['decision_points']} 个决策点、{c['valid_checks']} 个计分判断。",
        "",
        f"每次最多 {summary['session_limit']} 场、{summary['point_limit']} 个决策点。"
        f"至少 {j['minimum_successes']} 次同时满足总分偏差不超过 3 分且五维各不超过 7 分，"
        "联合通过率的单侧 95% Clopper–Pearson 下限才达到 95%。缺少独立展示分的轮次计为未通过。",
        "",
        "| 项目 | 全量分 | 抽样中位数 | 范围 | 绝对偏差第 95 百分位 | 达标次数 | 缺分次数 |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for k, metric in summary["metrics"].items():
        band = f"{metric['min']:.2f}–{metric['max']:.2f}" if "min" in metric else "—"
        med = f"{metric['median']:.2f}" if "median" in metric else "—"
        err = f"{metric['p95_abs_error_pp']:.2f}" if "p95_abs_error_pp" in metric else "—"
        label = "总分" if k == "total" else k
        lines.append(f"| {label} | {summary['baseline'][k]:.2f} | {med} | {band} | {err} | "
                     f"{metric['successes']} | {metric['missing']} |")
    support = summary["d4_coverage"]
    lines.extend(["", f"D4 中两题都有有效判定 {support['both']} 次，只覆盖方向取舍 {support['direction_only']} 次，"
                  f"只覆盖授权监督 {support['delegation_only']} 次，两题都未覆盖 {support['neither']} 次。"
                  "这项覆盖说明不另设计分或通过条件。",
                  "", "分位数和范围只使用有读数的轮次。达标率按全部轮次计算。"
                  "这项实验固定了同一人的历史、切分、复核和判定，衡量更换抽样种子带来的波动。"
                  "置信区间仅描述在该固定总体下的重复抽样，不涵盖模型重判误差或跨人可比性。", ""])
    return "\n".join(lines)


def run(snapshot, eval_dir, output):
    output = local.artifact(output)
    if output.exists() and any(output.iterdir()):
        raise InvalidCensus("Choose a new or empty results directory")
    frame = load_census(Path(snapshot), Path(eval_dir))
    print(f"Verified {frame.coverage['readable_sessions']} sessions and {len(frame.points)} decisions", flush=True)
    start = time.monotonic()
    rows = []
    for i in range(REPEATS):
        rows.append(draw(frame, str(i)))
        if (i + 1) % 100 == 0:
            print(f"{i + 1}/{REPEATS} draws in {time.monotonic()-start:.1f}s", flush=True)
    summary = summarize(frame, rows)
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent) as staging:
        folder = Path(staging)
        payload = "".join(json.dumps(row, sort_keys=True, allow_nan=False) + "\n" for row in rows)
        summary["draws_sha256"] = hashlib.sha256(payload.encode()).hexdigest()
        (folder / "draws.jsonl").write_bytes(payload.encode())
        (folder / "summary.json").write_text(json.dumps(summary, indent=2, allow_nan=False) + "\n", encoding="utf-8")
        (folder / "summary.md").write_text(render_summary(summary), encoding="utf-8")
        if output.exists():
            output.rmdir()
        folder.rename(output)
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snapshot", required=True, type=Path)
    parser.add_argument("--eval-dir", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    try:
        summary = run(args.snapshot, args.eval_dir, args.output)
    except InvalidCensus as exc:
        parser.exit(2, f"Census verification failed: {exc}\n")
    except (OSError, KeyError, ValueError, TypeError, AttributeError, ArithmeticError) as exc:
        parser.exit(2, f"Unable to validate frozen inputs or write results ({type(exc).__name__}).\n")
    print(json.dumps(summary["joint"], allow_nan=False))
    return 0 if summary["joint"]["accepted"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
