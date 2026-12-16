"""No real history, model calls, or network. Include exact design checks."""
from collections import Counter
from fractions import Fraction
import itertools
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from scripts import replay_sampling_candidate as experiment
from scripts.resample_census import InvalidCensus, load_census
from semantic import sampling_candidate as design
from semantic.pipeline import evaluate_snapshot
from semantic.sampler import DEFAULT_MAX_DECISIONS, DEFAULT_MAX_SESSIONS, SAMPLING_DESIGN_VERSION
from tests.test_resample_census import Fiction, fixture


def rows(depths):
    return [{"client": f"client-{i % 2}", "session_id": str(i),
             "started_at": f"2026-0{i % 3 + 1}-08",
             "turns": [{"user_text": "fiction"}] * n} for i, n in enumerate(depths)]


class Rounding(unittest.TestCase):
    def test_all_coin_paths_preserve_marginals_and_prefix_bounds(self):
        # Branch on every possible coin outcome with its exact probability.
        # This checks all three merge cases, including integer boundaries.
        keys = [("a", 1), ("a", 2), ("b", 1), ("b", 2), ("c", 1)]
        sizes = dict(zip(keys, [1, 3, 8, 2, 3]))
        mass = dict(zip(keys, [23, 7, 2, 2, 3]))
        for cap in range(1, sum(sizes.values()) + 1):
            p = design._probabilities(sizes, mass, cap)
            target = {k: sizes[k] * p[k] for k in keys}
            self.assertEqual(sum(target.values()), cap)
            self.assertTrue(all(0 < x <= 1 for x in p.values()))
            means = Counter()
            total = Fraction()
            for decisions in itertools.product((False, True), repeat=len(keys) - 1):
                branch = iter(decisions)
                path_weight = Fraction(1)

                def coin(_key, top, bottom):
                    nonlocal path_weight
                    pick = next(branch)
                    path_weight *= Fraction(top if pick else bottom - top, bottom)
                    return pick

                with patch.object(design, "_coin", coin):
                    counts = design._quotas(sizes, p, "exact")
                if any(branch):  # exactly one canonical suffix per completed path
                    continue
                total += path_weight
                self.assertEqual(sum(counts.values()), cap)
                for k in keys:
                    self.assertLess(abs(counts[k] - target[k]), 1)
                    means[k] += counts[k] * path_weight
                for label in "abc":
                    self.assertLess(abs(sum(counts[k] - target[k] for k in keys if k[0] == label)), 1)
            self.assertEqual(total, 1)
            self.assertEqual(means, target)

    def test_caps_and_saturation(self):
        self.assertEqual(design._probabilities({"a": 1, "b": 9}, {"a": 99, "b": 1}, 3),
                         {"a": 1, "b": Fraction(2, 9)})
        for limit in (0, -1, False, 1.5):
            with self.assertRaises(ValueError):
                design.select_sessions({}, "0", limit)
            with self.assertRaises(ValueError):
                design.select_points({}, {}, {}, "0", limit)
        self.assertEqual(design.select_sessions({}, "0", None), {})
        self.assertEqual(design.select_points({}, {}, {}, "0", 1), {})

    def test_non_integral_total_is_not_accepted(self):
        with self.assertRaises(ArithmeticError):
            design._quotas({("x",): 3}, {("x",): Fraction(1, 2)}, "a")


class Selection(unittest.TestCase):
    def test_release_defaults_and_small_populations(self):
        self.assertEqual((SAMPLING_DESIGN_VERSION, DEFAULT_MAX_SESSIONS, DEFAULT_MAX_DECISIONS), (8, 260, 555))
        self.assertEqual(design.budgets(1), (260, 555))
        self.assertEqual(design.budgets(140), (260, 555))
        self.assertEqual(design.budgets(141), (260, 554))
        self.assertEqual(design.budgets(259), (260, 436))
        self.assertEqual(design.budgets(260), (260, 435))
        self.assertEqual(design.budgets(180), (260, 515))
        self.assertEqual(design.budgets(1000), (260, 435))

    def test_size_bands_use_no_outcomes_and_always_keep_positive_support(self):
        thresholds = [14000, 42000, 98000, 210000, 434000]
        for band, value in enumerate(thresholds):
            self.assertEqual(design.length_band(value - 1), band)
            self.assertEqual(design.length_band(value), band + 1)
        self.assertEqual(design.length_band(10**9), 5)
        for invalid in (-1, True, 2.5):
            with self.assertRaises(ValueError):
                design.length_band(invalid)
        blocks = (design.Block(("D1-C1",), ("framing_request",), ("small", "big")),)
        a, b = design.with_length_bands(blocks, {"big": 500000, "small": 100})
        self.assertEqual((a.points, b.points), (("small",), ("big",)))
        sizes = {(k.questions, k.actions): 1 for k in (a, b)}
        for light in (False, True):
            mass = design._point_mass(sizes, dict.fromkeys(sizes, 1), light=light)
            p, q = design._probabilities(sizes, mass, 1).values()
            self.assertEqual(p + q, 1)
            self.assertGreater(q, 0)
            self.assertAlmostEqual(float(q / p), 2 ** -1.5)

    def test_light_and_standard_have_independent_session_designs(self):
        frame = design.population(rows([1, 4] * 50))
        for light, expected in ((False, Fraction(3, 2)), (True, Fraction(2))):
            inclusion = {}
            draw = design.select_sessions(frame, "x", 50, inclusion=inclusion, light=light)
            self.assertEqual(len(draw), 50)
            self.assertEqual(sum(inclusion.values()), 50)
            self.assertEqual(inclusion["client-1:1"] / inclusion["client-0:0"], expected)

    def test_session_selection_is_blind_to_text_actions_and_outcomes(self):
        base = rows([1, 3, 9, 33] * 12)
        transformed = json.loads(json.dumps(base))
        for i, r in enumerate(transformed):
            r["turns"][0].update(user_text="交接模板" if i % 2 else "重新开始",
                                  steps=[{"write_paths": ["AGENTS.md"], "outcome": "success"}])
            r["verdict"] = "STRONG"
            r["events"] = ["cross_session_handoff"]
        changed = design.population(transformed[::-1])
        raw = design.population(base)
        self.assertEqual(raw, changed)
        for seed in range(30):
            self.assertEqual(design.select_sessions(raw, seed, 17), design.select_sessions(changed, str(seed), 17))
        with self.assertRaises(ValueError):
            design.population(base + [base[0]])

    def test_extreme_session_retained_without_eliminating_any_short_session(self):
        frame = design.population(rows([1] * 30 + [3] * 6 + [600]))
        union = set()
        for seed in range(80):
            selected = design.select_sessions(frame, seed, 12)
            self.assertEqual(len(selected), 12)
            self.assertEqual(selected["client-0:36"], 1)
            for key, p in selected.items():
                n = frame[key].turns
                if n < 600:
                    self.assertEqual(p, Fraction(22 if n == 1 else 33, 78))
            union.update(selected)
        self.assertEqual(union, set(frame))

    def test_shared_decision_has_all_questions_and_single_probability(self):
        def event(q, t):
            return {"check_id": q, "event_turn_indices": [1, t], "event_type": "framing_request"}

        arc = {"ep_uid": "arc", "candidate_checks": [event("D1-C1", 2), event("D1-C2", 2),
                                                    event("D1-C2", 2), event("D1-C1", 3)]}
        a, b = design.candidate_blocks([arc])
        self.assertEqual(a.questions, ("D1-C1", "D1-C2"))
        self.assertEqual(a.points, ("arc/decision/2",))
        frame = design.population(rows([4]))
        first = design.select_sessions(frame, 0, None)
        sid = next(iter(first))
        observed = {}
        for seed in range(80):
            selected = design.select_points(frame, first, {sid: [a, b]}, seed, 1)
            self.assertEqual(len(selected), 1)
            self.assertEqual(selected, design.select_points(frame, first, {sid: [b, a]}, seed, 1))
            observed.update(selected)
        self.assertGreater(observed[a.points[0]], observed[b.points[0]])
        self.assertEqual(sum(observed.values()), 1)
        with self.assertRaises(ValueError):
            design.candidate_blocks([arc, arc])
        with self.assertRaises(ValueError):
            design.select_points(frame, first, {sid: [a, a]}, 0, None)

    def test_only_selected_l2_inputs_and_inverse_probabilities(self):
        frame = design.population(rows([1, 3, 2]))
        ids = list(frame)
        first = {ids[0]: Fraction(1, 4), ids[1]: Fraction(1, 2)}
        block = lambda uid: design.Block(("D4-C1",), ("decision_fork",), (uid,))
        # There is deliberately no L2 record for the third session.
        blocks = {ids[0]: [block("a")], ids[1]: [block("b")]}
        seen = Counter()
        for seed in range(1200):
            selected = design.select_points(frame, first, blocks, seed, 1)
            # Priorities are rounded at 46 bits, then inclusion probabilities are exact.
            a, b = round(2**47 / 3), round(2**46 / 3)
            self.assertIn(selected, ({"a": Fraction(a, a+b)}, {"b": Fraction(b, a+b)}))
            seen.update(selected.keys())
        self.assertLess(abs(seen["a"] - 800), 70)

    def test_different_coverage_uses_only_present_questions(self):
        # With one represented question each, D1 and D4 get the same priority.
        cells = {(("D1-C1",),): 10, (("D4-C1",),): 10}
        weights = design._point_mass(cells, dict.fromkeys(cells, 1))
        self.assertEqual(len(set(weights.values())), 1)

    def test_permutation_and_session_balance(self):
        records = rows([5] * 12)
        for r in records:
            r.update(client="same", started_at="2026-02-01")
        frame = design.population(records)
        first = design.select_sessions(frame, 4, 12)
        blocks = {s: [design.Block(("D4-C1",), ("decision_fork",),
                                   tuple(f"{s}:{i}" for i in range(5)))] for s in first}
        for seed in range(10):
            picked = design.select_points(frame, first, blocks, seed, 23)
            self.assertEqual(len(picked), 23)
            self.assertEqual(set(picked.values()), {Fraction(23, 60)})
            self.assertEqual(picked, design.select_points(frame, dict(reversed(list(first.items()))), blocks, seed, 23))
            self.assertEqual(set(Counter(u.rsplit(":", 1)[0] for u in picked).values()), {1, 2})


class CandidateReplay(unittest.TestCase):
    def test_fictional_full_census_and_no_identifiers_in_outputs(self):
        with TemporaryDirectory() as d:
            root = Path(d)
            snapshot, full = root / "snapshot", root / "eval"
            fixture(snapshot)
            evaluate_snapshot(snapshot, full, Fiction(), workers=1, batch_mode=False, max_retries=1, force_full=True)
            frame = load_census(snapshot, full)
            replay = experiment.Replay(frame)
            self.assertEqual(len(replay.population), 17)
            self.assertEqual(sum(not v for v in replay.blocks.values()), 1)
            for design_id in (experiment.CONTROL, experiment.CANDIDATE):
                row = replay.draw("701", design_id)
                self.assertEqual(row["scores"], frame.baseline)
                self.assertTrue(row["joint_pass"])
                self.assertNotIn("secret-", json.dumps(row))
                with self.assertRaises(InvalidCensus):
                    experiment.summarize(replay, design_id, [row], 701)
            _, sessions, points = replay.sample("701", 10, 12)
            self.assertEqual((len(sessions), len(points)), (10, 12))
            frame.points.popitem()
            with self.assertRaises(InvalidCensus):
                experiment.Replay(frame)
            with self.assertRaises(InvalidCensus):
                experiment.run(snapshot, full, full)
