#!/usr/bin/env python3
"""Compare event routing and fixed or end-to-end judgements on fictional choices.

A dry run validates the fixture and performs no model calls. An explicit --live
uses the logged-in agent subscription (backend `codex_cli`) with no tools, API keys or real sessions.
Expectations and scenario names never enter the worker input. Unlisted events
are unlabelled, not negatives. These pairs are distinct from startup canaries.
"""
from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
import sys
import threading

ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))

from semantic.action_review import review_cli
from semantic.cache import SemanticCache
from semantic.context_builder import SessionView, TurnView
from semantic.l2_segmenter import _attach_episode_metadata, prompt_sha256 as l2_hash, segment_session
from semantic.l3_judge import judge_decision_point, prompt_sha256 as l3_hash
from semantic.llm_client import CodexCLIBackend, LLMError, MeteredBackend, subscription_cli_ready
from semantic.schemas import ALL_VERDICTS, EVENT_TO_CHECKS

FIXTURE = ROOT / "tests" / "fixtures" / "decision_boundaries.json"
EXTRA_PANELS = {
    name: ROOT / "tests" / "fixtures" / f"decision_{name}.json"
    for name in ("transfer", "premises", "joint", "edges", "methods")
}


def samples():
    suite = json.loads(FIXTURE.read_text(encoding="utf-8"))
    keys = set()
    suite.update({key: json.loads(path.read_text(encoding="utf-8")) for key, path in EXTRA_PANELS.items()})
    for subset in ("development", "holdout", *EXTRA_PANELS):
        choices = set()
        for row in suite[subset]:
            if (row["id"] in keys or not row.get("choice") or row["choice"] in choices
                    or not (row.get("absent") or row.get("expect"))
                    or set(row["absent"]) - EVENT_TO_CHECKS.keys()):
                raise ValueError(f"Invalid case {row['id']}")
            keys.add(row["id"])
            choices.add(row["choice"])
            for et, cid, verdict in row["expect"]:
                if et in row["absent"] or cid not in EVENT_TO_CHECKS[et] or verdict not in ALL_VERDICTS:
                    raise ValueError(f"Contradictory expectation in {row['id']}")
            yield subset, row


def packet(case):
    ident = hashlib.sha256(case["choice"].encode()).hexdigest()[:16]
    turns = []
    if case.get("before"):
        turns.append(TurnView(1, "a", None, case["before"], "complete", "scorable",
                              assistant_text=case["reply"]))
    idx = len(turns) + 1
    turns.append(TurnView(idx, "b", None, case["choice"], "complete", "scorable"))
    view = SessionView("local_export", ident, turns, is_calibration=True)
    events = [{"event_type": ev, "turn_indices": [idx], "target": f"item-{i}"}
              for i, ev in enumerate(dict.fromkeys(e[0] for e in case["expect"]))]
    episode, = _attach_episode_metadata(view, [
        {"stage": case["stage"], "u_start": idx, "u_end": idx, "events": events}
    ])
    return view, episode


def measure(rows):
    summary = Counter()
    for result in rows:
        summary["cases"] += 1
        expected = result.get("expect", [])
        required = {key for key, _, _ in expected}
        absent = set(result.get("absent", []))
        summary["required"] += len(required)
        summary["labelled"] += len(expected)
        summary["forbidden"] += len(absent)
        if "review_capacity" in required:
            summary["review_capacity_cases"] += 1
        if result.get("error"):
            summary["incomplete"] += 1
            summary["unassessed_required"] += len(required)
            summary["unassessed_forbidden"] += len(absent)
            summary["unassessed_labels"] += len(expected)
            continue
        events = result["events"]
        summary["found"] += len(required.intersection(events))
        summary["false_positive"] += len(absent.intersection(events))
        summary["duplicate_labels"] += sum(max(0, events.count(e) - 1) for e in required)
        if "review_capacity" in required:
            summary["paired_review_sources"] += bool(result.get("paired_review_sources"))
        tiers = result["tiers"]
        for _, cid, tier in expected:
            summary["correct"] += tiers.get(cid) == tier
        summary["exact_opportunities"] += required.issubset(events) and absent.isdisjoint(events) and all(
            events.count(e) == 1 for e in required)
    return dict(summary)


def compare_panel(panel, backend, cache, pool, digest, *, end_to_end=False):
    """Use synthetic transcript order. Keep fixed-candidate and actual-routing trials separate."""
    cases = [packet(row) for row in panel]
    stop = threading.Event()
    output = [{key: row[key] for key in ("id", "expect", "absent")} for row in panel]

    def error(pos, exc):
        output[pos]["error"] = type(exc).__name__
        if "429" in str(exc) or "usage limit" in str(exc).lower():
            stop.set()

    def segment(pos):
        if stop.is_set():
            output[pos]["error"] = "paused"
            return None
        view, _ = cases[pos]
        try:
            return segment_session(view, backend, cache=cache, manifest_sha256=digest, independent=True, max_retries=2)
        except LLMError as exc:
            error(pos, exc)
            return None

    rows = list(pool.map(segment, range(len(cases))))
    pairs = [(v, row) for (v, _), row in zip(cases, rows, strict=True) if row is not None]
    review = None
    if end_to_end and not stop.is_set():
        pairs, review, failed = review_cli(pairs, backend, pool, cache=cache, snapshot=digest, batched=True,
                                           max_retries=2, continue_on_error=True)
        for i, (view, _) in enumerate(cases):
            if view.target_key in failed:
                output[i]["error"] = "review_failed"
    routed = {v.target_key: row for v, row in pairs}

    def grade(pos):
        out = output[pos]
        if out.get("error") or stop.is_set():
            out.setdefault("error", "paused")
            return
        view, ep = cases[pos]
        cutoff = ep["u_end"]
        arcs = routed[view.target_key]["episodes"]
        out["events"] = [ev["event_type"] for arc in arcs for ev in arc["events"]
                         if max(ev["turn_indices"]) == cutoff]
        if "review_capacity" in out["events"]:
            checked = routed[view.target_key].get("review_capacity_sources", {})
            out["paired_review_sources"] = any(
                (c.get("capacity_source_turns") or checked.get(c["candidate_id"]))
                for arc in arcs for c in arc["candidate_checks"]
                if c["event_type"] == "review_capacity" and max(c["event_turn_indices"]) == cutoff)
        out["tiers"] = {}
        if end_to_end:
            ep = next(arc for arc in arcs if arc["u_start"] <= cutoff <= arc["u_end"])
        if not any(max(c["event_turn_indices"]) == cutoff for c in ep["candidate_checks"]):
            return
        try:
            scored = judge_decision_point(view, ep, cutoff, backend, cache=cache,
                                          manifest_sha256=digest, max_retries=2)
        except LLMError as exc:
            error(pos, exc)
            return
        expected = {(kind, cid) for kind, cid, _ in out["expect"]}
        for bucket in ("checks", "not_triggered", "excluded_model_only"):
            for c in scored[bucket]:
                kind, cid = c["event_type"], c["check_id"]
                if (kind, cid) in expected:
                    # Multiple guesses may not match the most flattering verdict.
                    out["tiers"][cid] = "DUPLICATE" if cid in out["tiers"] else c["verdict"]

    list(pool.map(grade, range(len(cases))))
    return output, review


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="Use the logged-in agent subscription for fictional cases")
    parser.add_argument("--model", help="Explicit subscription model for --live")
    parser.add_argument("--effort", choices=("low", "medium"), default="low")
    parser.add_argument("--panel", choices=("development", "holdout", *EXTRA_PANELS), default="development")
    parser.add_argument("--end-to-end", action="store_true", help="Grade actual L2 candidates at the chosen cutoff")
    parser.add_argument("--output", type=Path, help="Directory for this panel's local receipt and checkpoint cache")
    parser.add_argument("--workers", type=int, default=3)
    parser.add_argument("--standard", action="store_true", help="Use the standard agent worker profile")
    args = parser.parse_args()
    panel = [row for group, row in samples() if group == args.panel]
    for row in panel:
        packet(row)
    if not args.live:
        print(f"{len(panel)} fictional cases ready. No model calls.")
        return
    if not args.output or not args.model or args.workers < 1:
        parser.error("--live requires --output, --model and positive workers")
    if not subscription_cli_ready("codex_cli", strict=True):
        parser.error("Subscription login required")
    backend = MeteredBackend(CodexCLIBackend(model=args.model, reasoning_effort=args.effort, judge_only=not args.standard))
    digest = hashlib.sha256(EXTRA_PANELS.get(args.panel, FIXTURE).read_bytes()).hexdigest()
    args.output.mkdir(parents=True, exist_ok=True)
    with SemanticCache(args.output / "checks.sqlite") as cache, ThreadPoolExecutor(args.workers) as pool:
        results, review = compare_panel(panel, backend, cache, pool, digest, end_to_end=args.end_to_end)
    summary = measure(results)
    report = {"suite_sha256": digest, "l2": l2_hash(), "l3": l3_hash(), "model": backend.model_id,
              "panel": args.panel, "profile": "standard" if args.standard else "judge_only",
              "end_to_end": args.end_to_end, "action_review": review, "summary": summary,
              "rows": results, "usage_this_run": backend.usage}
    output_name = "end-to-end.json" if args.end_to_end else "results.json"
    (args.output / output_name).write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(summary, backend.usage)
    if summary.get("incomplete"):
        raise SystemExit(2)


if __name__ == "__main__":
    main()
