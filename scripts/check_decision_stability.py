#!/usr/bin/env python3
"""Offline one-cell perturbation test. No logs, model or external services.

Both draws keep q of N, with the same action subtypes and equal marginal
probabilities. Compare the previous systematic grid with the current design
when one seat or one eligible point changes, holding the random seed fixed.
"""
from __future__ import annotations

import argparse
from collections import Counter
import json
from pathlib import Path
import random
from statistics import mean, pstdev
import sys

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from semantic.context_builder import SessionView
from semantic.sampler import _draw_decision_cells, _rank, _systematic_indices

CELL = ("D5", "D5-C1")
FRAMES = {"single": [1] * 160, "equal": [4] * 40, "uneven": [1, 2, 4, 9] * 10,
          "concentrated": [1] * 40 + [14, 23, 32, 51]}


def fixture(sizes):
    inventory, labels, grades = {}, {}, {}
    rng = random.Random(42)
    for i, size in enumerate(sizes):
        view = SessionView("fiction", str(i), [])
        session_grade = rng.randrange(3) / 2
        for turn in range(size):
            uid = f"{view.target_key}/decision/{turn}"
            inventory[uid] = (view, view.target_key, turn)
            labels[uid] = ["method_design" if i % 5 == 0 else "method_reuse_opportunity"]
            grades[uid] = {"independent": rng.randrange(3) / 2, "by_session": session_grade,
                           "by_size": float(size >= 5)}
    return inventory, labels, grades


def draw(frame, quota, salt, *, grid=False):
    inventory, labels, _ = frame
    if grid:
        def order(uid):
            return ("method_design" not in labels[uid], _rank(f"block|{salt}", inventory[uid][0].target_key),
                    _rank(f"episodes|{salt}", uid), uid)
        ordered = sorted(inventory, key=order)
        n = len(ordered)
        offset = random.Random(f"offset|{salt}|{CELL[-1]}").randrange(n)
        return {ordered[i] for i in _systematic_indices(n, quota, offset)}
    points, weights, _ = _draw_decision_cells({CELL: list(inventory)}, {CELL: quota}, inventory, salt, labels)
    if len(set(points)) != quota or set(weights.values()) != {len(inventory) / quota}:
        raise AssertionError("Changed the budget or inclusion weights")
    return set(points)


def compare(sizes, repeats, quota=32):
    base = fixture(sizes)
    extended = fixture([*sizes, 1])
    truth = {kind: mean(row[kind] for row in base[2].values()) for kind in ("independent", "by_session", "by_size")}
    result = {}
    for grid, name in ((True, "grid"), (False, "ranked_blocks")):
        counts = Counter()
        errors = {kind: [] for kind in truth}
        for index in range(repeats):
            salt = str(index)
            selected = draw(base, quota, salt, grid=grid)
            added_seat = draw(base, quota + 1, salt, grid=grid)
            added_point = draw(extended, quota, salt, grid=grid)
            counts["replaced_with_extra_seat"] += len(selected - added_seat)
            counts["replaced_with_extra_point"] += len(added_point - selected)
            counts["sessions"] += len({base[0][uid][0].target_key for uid in selected})
            for kind, target in truth.items():
                errors[kind].append(100 * (mean(base[2][uid][kind] for uid in selected) - target))
        result[name] = {key: round(value / repeats, 3) for key, value in counts.items()}
        result[name]["score_difference_pp"] = {
            kind: {"mean": round(mean(values), 3), "sd": round(pstdev(values), 3)}
            for kind, values in errors.items()
        }
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repeats", type=int, default=500)
    args = parser.parse_args()
    if args.repeats <= 0:
        parser.error("repeats must be positive")
    print(json.dumps({k: compare(sizes, args.repeats) for k, sizes in FRAMES.items()}, indent=2))
