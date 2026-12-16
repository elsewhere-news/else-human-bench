#!/usr/bin/env python3
"""Compare design 6 with the shipping sampler on an authorized, verified full census.

This script does not scan, call a model, submit a score, or alter the original
acceptance test. A new random seed tests sampling on the same frozen history.
"""
from __future__ import annotations

import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
from statistics import median
import sys
import tempfile

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pipeline import local_paths as local
from scripts.resample_census import (
    CONTROL_DESIGN, CONTROL_LIMITS, MARGINS, REPEATS, VERSIONS, InvalidCensus, _distribution, _scores,
    classify, confidence, load_census, minimum_passes, replay, replay_v6,
)
from semantic import sampling_candidate as candidate
from semantic.sampler import SAMPLING_DESIGN_VERSION, compute_snapshot_gap_stats
from semantic.scoring import aggregate_scores

CONTROL = f"design-{CONTROL_DESIGN}"
CANDIDATE = f"design-{SAMPLING_DESIGN_VERSION}"
DESIGNS = {CONTROL: CONTROL_DESIGN, CANDIDATE: SAMPLING_DESIGN_VERSION}


class Replay:
    """Index the verified pre-grade inputs separately from the score lookup."""

    def __init__(self, frame):
        self.frame = frame
        self.population = candidate.population(frame.sessions)
        if self.population.keys() != frame.pairs.keys():
            raise InvalidCensus("Incomplete session inventory")
        self.blocks = {sid: candidate.candidate_blocks(r["episodes"]) for sid, (_, r) in frame.pairs.items()}
        self.keys = {sid: tuple(uid for block in groups for uid in block.points)
                     for sid, groups in self.blocks.items()}
        if (sum(map(len, self.keys.values())) != len(frame.points)
                or {uid for ids in self.keys.values() for uid in ids} != frame.points.keys()):
            raise InvalidCensus("Incomplete or duplicated point inventory")
        lengths = frame.input_lengths if frame.input_lengths is not None else dict.fromkeys(frame.points, 0)
        self.blocks = {sid: candidate.with_length_bands(groups, lengths) for sid, groups in self.blocks.items()}
        self.gaps = compute_snapshot_gap_stats(frame.sessions)
        self.limits = candidate.budgets(len(self.population))
        full, _, _ = self.sample("census", None, None)
        if _scores(full) != frame.baseline:
            raise InvalidCensus("Candidate census does not match the frozen scores")

    def sample(self, seed, sessions, points, *, light=False):
        """Independent replay of the original candidate for sampler parity tests."""
        p1 = candidate.select_sessions(self.population, seed, sessions, light=light)
        p2 = candidate.select_points(self.population, p1, self.blocks, seed, points, light=light)
        # Only after both draws can results be read. A whole decision enters
        # with every one of its verdicts, exclusions and untriggered checks.
        weights, records, grades = {}, [], []
        for sid, p in p1.items():
            view, record = self.frame.pairs[sid]
            records.append(record)
            selected = []
            for uid in self.keys[sid]:
                if uid in p2:
                    weights[uid] = float(1 / (p * p2[uid]))
                    selected.append(self.frame.points[uid])
            grades.append({"session_key": view.session_key, "episodes": selected})
        report = aggregate_scores(records, grades, episode_weights=weights,
                                  sampling_meta={"full_snapshot_gap_stats": self.gaps})
        return report, p1, p2

    def draw(self, seed, design):
        if design == CONTROL:
            report, first, second = replay_v6(self.frame, seed)
        elif design == CANDIDATE:
            report, first, second = replay(self.frame, seed)
        else:
            raise ValueError("Unknown design")
        sessions, points = first.session_weights, second.selected_ids
        scores = _scores(report)
        errors, passed = classify(self.frame.baseline, scores)
        checks = report["checks"]
        return {
            "seed": seed, "sessions": len(sessions), "points": len(points),
            "valid_checks": report["composite"]["total_valid_checks"],
            "scores": scores, "error_pp": errors, "passed": passed, "joint_pass": all(passed.values()),
            "counts": {k: c["n"] for k, c in checks.items()},
            "effective_n": {k: c["effective_n"] for k, c in checks.items()},
        }


def summarize(experiment, design, rows, start):
    if [r["seed"] for r in rows] != [str(i) for i in range(start, start + REPEATS)]:
        raise InvalidCensus("Seed schedule changed or incomplete")
    limits = CONTROL_LIMITS if design == CONTROL else experiment.limits
    threshold = minimum_passes(REPEATS)
    joint = confidence(sum(r["joint_pass"] for r in rows), REPEATS)
    joint.update(minimum_successes=threshold, passed=joint["successes"] >= threshold)
    checks = {}
    for code in rows[0]["counts"]:
        counts = [r["counts"][code] for r in rows]
        effective = [r["effective_n"][code] for r in rows]
        checks[code] = {"median_n": median(counts), "missing": counts.count(0),
                        "median_effective_n": median(effective), "below_eight": sum(x < 8 for x in effective)}
    return {
        "scope": "offline_frozen_census", "design": design,
        "versions": {**VERSIONS, "sampling_design_version": DESIGNS[design]},
        "session_limit": limits[0], "point_limit": limits[1],
        "seeds": {"first": str(start), "last": str(start + REPEATS - 1)},
        "input_sha256": experiment.frame.hashes, "baseline": experiment.frame.baseline,
        "census": experiment.frame.coverage, "joint": joint, "checks": checks,
        "metrics": {k: _distribution(rows, k) for k in MARGINS},
        "failure_patterns": dict(Counter(",".join(k for k in MARGINS if not r["passed"][k])
                                         for r in rows if not r["joint_pass"])),
    }


def run(snapshot, eval_dir, output, *, first_seed=0, batches=1):
    if first_seed < 0 or batches < 1:
        raise ValueError("Expected nonnegative start and positive batch count")
    output = local.artifact(output)
    if output.exists():
        raise InvalidCensus("Choose a new results directory")
    experiment = Replay(load_census(Path(snapshot), Path(eval_dir)))
    output.parent.mkdir(parents=True, exist_ok=True)
    results = []
    with tempfile.TemporaryDirectory(dir=output.parent) as staging:
        for batch in range(batches):
            start = first_seed + batch * REPEATS
            for design in (CONTROL, CANDIDATE):
                folder = Path(staging) / str(start) / design
                folder.mkdir(parents=True)
                rows = [experiment.draw(str(i), design) for i in range(start, start + REPEATS)]
                summary = summarize(experiment, design, rows, start)
                payload = "".join(json.dumps(row, sort_keys=True, allow_nan=False) + "\n" for row in rows).encode()
                summary["draws_sha256"] = hashlib.sha256(payload).hexdigest()
                (folder / "draws.jsonl").write_bytes(payload)
                (folder / "summary.json").write_text(json.dumps(summary, indent=2, allow_nan=False) + "\n",
                                                       encoding="utf-8")
                results.append(summary)
                print(start, design, json.dumps(summary["joint"]), flush=True)
        Path(staging).rename(output)
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snapshot", required=True, type=Path)
    parser.add_argument("--eval-dir", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--first-seed", type=int, default=0)
    parser.add_argument("--batches", type=int, default=1)
    args = parser.parse_args()
    try:
        run(args.snapshot, args.eval_dir, args.output, first_seed=args.first_seed, batches=args.batches)
    except (OSError, KeyError, ValueError, TypeError, AttributeError, ArithmeticError) as exc:
        parser.exit(2, f"Unable to verify or replay frozen census ({type(exc).__name__}).\n")


if __name__ == "__main__":
    main()
