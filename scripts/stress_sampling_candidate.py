#!/usr/bin/env python3
"""Compare the design 6 control and current sampler on fictional histories only."""
from __future__ import annotations

import argparse
from collections import Counter
import json
from pathlib import Path
import random
import sys

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts import stress_sampling
from scripts.replay_sampling_candidate import CANDIDATE, CONTROL, Replay
from scripts.resample_census import Census, _scores, classify, replay
from semantic.run_modes import LIGHT_SESSIONS, LIGHT_DECISIONS
from semantic.candidates import build_candidate_checks
from semantic.context_builder import SessionView
from semantic.l3_judge import decision_point_id
from semantic.sampler import _index_methods
from semantic.schemas import CHECKS, EVENT_TO_CHECKS

LEGACY_CASES = ("independent", "clustered", "sparse")
SIZES = {"brief": 120, "mix": 450, "rare": 450, "long": 260, "extra": 1200, "bimodal": 450, "uneven": 450}
CASES = (*LEGACY_CASES, *SIZES)
EVENTS = (
    "framing_request", "constrained_change", "unverified_claim_or_tradeoff", "external_fault_report",
    "agent_drift_or_stall", "delivery_or_release_gate", "revision_feedback", "decision_fork",
    "delegation_scope", "method_reuse_opportunity", "cross_session_handoff",
)


def fictional_history(case):
    """Use different session lengths, shared decisions, gaps and within-session correlations."""
    if case in LEGACY_CASES:
        return stress_sampling.population(case)
    rng = random.Random("stress-2026-12-" + case)
    sessions, pairs, votes = [], {}, {}
    for i in range(SIZES[case]):
        month = 12 * i // SIZES[case] + 1
        client = rng.choice(["A", "A", "A", "B", "C"])
        depth = rng.choice([1, 1, 1, 2, 2, 3, 3, 4, 6, 10, 12, 15, 20, 36, 54])
        if case == "brief":
            depth = rng.choice([8, 12])
        if case == "long":
            depth = rng.choice([20, 26, 42])
        if case == "uneven":
            depth = 175 if i % 50 == 0 else rng.choice([1, 2, 2, 4, 5, 6])
        view = SessionView(client, str(i), [])
        sessions.append({"client": client, "session_id": view.session_id, "started_at": f"2026-{month:02}-05",
                         "turns": [{"user_text": "x"}] * depth})
        arcs = []
        common = rng.random()
        for turn in range(1, depth + 1):
            if rng.random() < .40:
                continue
            event = rng.choices(EVENTS, weights=[20, 13, 8, 4, 2, 11, 21, 15, 2, 2, 1])[0]
            if (case == "rare" and event in ("method_reuse_opportunity", "cross_session_handoff")
                    and (depth > 6 or rng.random() < .1)):
                continue
            uid = f"{view.target_key}:{turn}"
            group = [event]
            if rng.random() < .18 and event not in ("cross_session_handoff", "framing_request"):
                group.append("framing_request")
            arcs.append({"ep_uid": uid, "stage": "S2", "evidence_status": "scorable", "u_start": turn, "u_end": turn,
                         "events": [{"event_type": k, "target": uid + "-" + k, "turn_indices": [turn]} for k in group]})
            point = decision_point_id(uid, turn)
            checks = []
            for action in group:
                for code in EVENT_TO_CHECKS[action]:
                    if CHECKS[code]["conditional"] and rng.random() < .54:
                        continue
                    x = rng.random()
                    if case == "bimodal":
                        verdict = "STRONG" if common < .5 else "FAIL"
                    else:
                        rate = {"D1": .84, "D2": .55, "D3": .72, "D4": .91, "D5": .68}[code[:2]]
                        if case == "uneven":
                            rate = .4 if depth > 40 else .9
                        if case == "rare" and action == "cross_session_handoff":
                            rate = .3
                        if rng.random() < .24:
                            x = common
                        verdict = "FAIL" if x > rate else "STRONG" if x < rate * .53 else "BASIC"
                    checks.append({"check_id": code, "target": uid + "-" + action,
                                   "verdict": verdict, "event_type": action})
            votes[point] = {"ep_uid": point, "checks": checks}
        pairs[view.session_id] = (view, {"session_key": view.session_key, "episodes": arcs})
    return sessions, pairs, votes


def prepare(case):
    sessions, inventory, points = fictional_history(case)
    pairs = {v.target_key: (v, r) for v, r in inventory.values()}
    candidates = {}
    for view, record in pairs.values():
        for arc in record["episodes"]:
            arc["candidate_checks"] = candidates[arc["ep_uid"]] = build_candidate_checks(view, arc)
    frame = Census(sessions, {}, set(), _index_methods(sessions, {}), pairs, candidates, points, {}, {}, {})
    frame.baseline = _scores(replay(frame, "census", sessions=None, decisions=None)[0])
    if None in frame.baseline.values():
        raise ValueError("Stress fixture lacks a reportable baseline")
    return Replay(frame)


def compare(case, repeats):
    trial = prepare(case)
    counts = Counter(c["check_id"] for p in trial.frame.points.values() for c in p["checks"])
    result = {"case": case, "sessions": len(trial.population), "points": len(trial.frame.points),
              "repeats": repeats, "full_checks": counts, "baseline": trial.frame.baseline}
    for design in (CONTROL, CANDIDATE):
        successes = missing = 0
        for i in range(repeats):
            row = trial.draw(f"fiction-{i}", design)
            successes += row["joint_pass"]
            missing += None in row["scores"].values()
        result[design] = {"successful": successes, "missing": missing}
    return result


def compare_modes(case, repeats):
    """Hold the history and verdicts fixed. Keep the same seed across budgets."""
    trial = prepare(case)
    result = {"case": case, "repeats": repeats}
    for name, limits in (("standard", trial.limits), ("light", (LIGHT_SESSIONS, LIGHT_DECISIONS))):
        counts = {"scored": 0, "five_visible": 0, "total_within_3": 0, "joint": 0, "reduced_credit": 0}
        errors = []
        for i in range(repeats):
            report, _, _ = trial.sample(f"fiction-{i}", *limits, light=name == "light")
            scores = _scores(report)
            delta, passed = classify(trial.frame.baseline, scores)
            counts["joint"] += all(passed.values())
            counts["total_within_3"] += passed["total"]
            counts["five_visible"] += None not in scores.values()
            counts["reduced_credit"] += any(d["effective_n"] < 5 for d in report["dimensions"].values())
            if scores["total"] is not None:
                counts["scored"] += 1
                errors.append(delta["total"])
        counts["total_mean_error_pp"] = round(sum(errors)/len(errors), 3) if errors else None
        counts["target_passes"] = counts["total_within_3" if name == "light" else "joint"]
        result[name] = counts
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repeats", type=int, default=1000)
    parser.add_argument("--case", choices=CASES)
    parser.add_argument("--compare-light", action="store_true", help="Compare both shipping budgets on identical seeds")
    args = parser.parse_args()
    if args.repeats < 1:
        parser.error("Repeats must be positive")
    for name in ((args.case,) if args.case else CASES):
        fn = compare_modes if args.compare_light else compare
        print(json.dumps(fn(name, args.repeats), allow_nan=False), flush=True)
