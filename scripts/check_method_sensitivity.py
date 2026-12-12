#!/usr/bin/env python3
"""Offline checks of coverage and automation sensitivity. No logs or model calls.

The material marker is deliberately separate from a fictional human decision.
The first-use alternative assumes perfect method identity. A shared filename
does not justify that assumption. Capping types is a sensitivity analysis only.
"""
from __future__ import annotations

import argparse
from collections import Counter
import json
import math
from pathlib import Path
import random
from statistics import mean, pstdev
import sys

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from semantic.sampler import _sample_month_depth
from semantic.scoring import aggregate_scores, credit_factor, dimension_estimate
from semantic.schemas import VERDICT_POINTS


def contribution(designs: int, adoptions: int, *, independent_methods=1, automatic=0, grouping="observed",
                 adoption_tier="BASIC"):
    """D5 contribution to a 100 point composite; the other dimensions are held constant."""
    if min(designs, adoptions, automatic) < 0 or independent_methods < 1:
        raise ValueError("Invalid fictional count")
    if adoption_tier not in VERDICT_POINTS:
        raise ValueError("Invalid adoption tier")
    if grouping not in {"observed", "first_adoption", "count_executions", "cap_roles"}:
        raise ValueError("Unknown grouping")
    if grouping == "cap_roles":
        # Within D5-C1 apply the existing cap on effective N to design and
        # adoption separately. This fictional panel has equal weights, no C2.
        groups = [(n, value) for n, value in ((designs, 1), (adoptions, VERDICT_POINTS[adoption_tier])) if n]
        neff, observed = dimension_estimate(groups)
        return {"count": designs + adoptions,
                "observed_pct": round(100 * observed, 2) if observed is not None else None,
                "contribution": round(20 * ((observed or 0) * credit_factor(neff)), 2)}
    if grouping == "first_adoption":
        adoptions = min(independent_methods, adoptions)
    types = [("method_design", "STRONG")] * designs + [("method_reuse_opportunity", adoption_tier)] * adoptions
    automatic_tier = "BASIC" if grouping == "count_executions" else "EXCLUDED_MODEL_ONLY"
    types.extend([("method_reuse_opportunity", automatic_tier)] * automatic)
    rows = []
    for index, (action, tier) in enumerate(types):
        model_only = tier == "EXCLUDED_MODEL_ONLY"
        check = {"target": "repeatable", "check_id": "D5-C1", "event_type": action,
                 "actor_attribution": "model_only_uncredited" if model_only else "human_authored",
                 "verdict": tier}
        bucket = "excluded_model_only" if model_only else "checks"
        rows.append({"session_key": ["fiction", str(index)], "episodes": [{"ep_uid": str(index), bucket: [check]}]})
    d = aggregate_scores([], rows)["dimensions"]["D5"]
    return {"count": d["n"], "observed_pct": d["observed_score_pct"],
            "contribution": round(20 * d["credit_score"], 2)}


def automation_contrasts():
    out = []
    # Same work volume, different human involvement. No outcomes are used.
    for designs, adoptions, methods in ((1, 0, 1), (1, 1, 1), (1, 4, 1), (1, 9, 1),
                                        (1, 100, 1), (5, 0, 5), (5, 4, 1), (5, 100, 5),
                                        (0, 8, 1), (0, 8, 8)):
        observed = 100 - adoptions
        row = {"designed": designs, "manual": adoptions, "methods": methods, "automatic": observed}
        for policy in ("observed", "first_adoption", "count_executions", "cap_roles"):
            row[policy] = contribution(designs, adoptions, independent_methods=methods, automatic=observed,
                                       grouping=policy)
        out.append(row)
    # The cap that saves a rare good design from dilution also reduces the
    # influence of genuinely bad, repeated adoption decisions.
    out.append({"designed": 5, "manual": 100, "methods": 5, "automatic": 0, "adoption_tier": "FAIL",
                **{policy: contribution(5, 100, independent_methods=5, grouping=policy, adoption_tier="FAIL")
                   for policy in ("observed", "first_adoption", "count_executions", "cap_roles")}})
    return out


def frame(mode):
    """480 fictional sessions. The random state is independent of the draw seed."""
    rng = random.Random("synthetic" + mode)
    sessions = []
    markers = set()
    for i in range(480):
        n = rng.choice((1, 4, 9, 31))
        flag = (i % 40 == 0 if mode == "rare" else i // 40 == 8 if mode == "clustered"
                else rng.random() < (0.24 if mode == "many" else 0.07))
        if flag:
            markers.add(f"fiction:{i}")
        sessions.append({"session_id": str(i), "client": "fiction", "started_at": f"2026-{i // 40+1:02d}-01",
                         "human_turn_count": n})
    return sessions, markers


def compare(mode: str, runs: int):
    sessions, markers = frame(mode)
    labels = {}
    # A marker may be noisy, irrelevant, predictive, or inversely related to a
    # human choice. Compare counts against a known synthetic population.
    rng = random.Random("independent-choices-" + mode)
    for name, with_marker, without_marker in (("write", 1, 0), ("predictive", 0.5, 0.01),
                                               ("uninformative", 0.06, 0.06), ("inverse", 0, 0.06)):
        labels[name] = {f"fiction:{i}" for i in range(len(sessions))
                        if rng.random() < (with_marker if f"fiction:{i}" in markers else without_marker)}
    results = {name: {label: [] for label in labels} for name in ("original", "balanced")}
    for seed in range(runs):
        for name, leads in (("original", None), ("balanced", markers)):
            _, weights, cells = _sample_month_depth(sessions, 140, str(seed), method_changes=leads)
            if len(weights) != 140 or not math.isclose(sum(weights.values()), len(sessions)):
                raise AssertionError("Sampling weights or size changed")
            if name == "original":
                control = cells
            elif control != cells:
                raise AssertionError("Month/depth quotas or probabilities changed")
            for label, positives in labels.items():
                seen = positives.intersection(weights)
                err = sum(weights[k] for k in seen) - len(positives)
                results[name][label].append((len(seen), err))
    summary = {}
    for name, group in results.items():
        summary[name] = {}
        for label, observations in group.items():
            counts, errors = zip(*observations)
            summary[name][label] = {
                "population": len(labels[label]), "min": min(counts), "max": max(counts),
                "mean": round(mean(counts), 3), "std": round(pstdev(counts), 3),
                "weighted_count_rmse": round(mean(e * e for e in errors)**0.5, 3),
                "misses": Counter(counts)[0],
            }
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=int, default=500)
    args = parser.parse_args()
    if args.runs < 1:
        parser.error("runs must be positive")
    print(json.dumps({"repeats_per_frame": args.runs, "automation": automation_contrasts(),
                      "sampling": {name: compare(name, args.runs)
                                   for name in ("rare", "clustered", "many", "sparse")}}, indent=2))
