"""Synthetic checks for local method leads, balanced rounding and exposure."""
from collections import Counter
from copy import deepcopy
from itertools import product
import math
import unittest
from unittest.mock import patch

from semantic.method_evidence import design_coverage, linked_method_keys, method_change_keys
from semantic.sampler import _balanced_counts, _ranked_block_draw, plan_decision_sample, plan_semantic_sample
from tests.test_episode_sampling import arc_population
from tests.test_sampler_and_weighting import _make_session


def session(key, path="skills/notes/SKILL.md"):
    row = _make_session("fiction", key, turns=1)
    row.update(workspace_path="/project", account_id="same")
    row["turns"][0]["steps"] = [dict(outcome="success", write_paths=[path], tool_name="write")]
    return row


def telemetry():
    return {"M5": {"codify_to_reuse_conversion": {"evidence": [
        {"object": ["file", "/project/skills/notes/SKILL.md"], "writing_session": ["fiction", "a"],
         "reading_session": ["fiction", "b"], "written_at": "2026-04-08T01:02:00Z",
         "read_at": "2026-04-08T01:03:00Z"}
    ]}}}


class MethodEvidence(unittest.TestCase):
    def test_design_visibility_uses_reviewed_candidates_without_changing_the_draw(self):
        from semantic.context_builder import SessionView
        sessions = [session("has-file"), session("has-cue", "draft.md"), session("spoken", "notes.md")]
        plan = plan_semantic_sample(sessions, d5_cues={"fiction:has-cue"})
        self.assertEqual(plan.method_leads, {"fiction:has-file", "fiction:has-cue"})
        self.assertNotIn("has-file", str(plan.metadata))
        self.assertEqual(plan.session_weights, plan_semantic_sample(sessions).session_weights)
        pairs = [(SessionView("fiction", s["session_id"], []), {"episodes": [{"candidate_checks": [
            {"event_type": "method_design"}, {"event_type": "method_design"}]}]}) for s in sessions]
        self.assertIsNone(design_coverage(pairs, None))
        self.assertEqual(design_coverage(pairs, plan.method_leads), {"candidate_sessions": 3, "without_lead": 1})
        pairs[-1][1]["episodes"][0]["candidate_checks"] = [{"event_type": "method_reuse_opportunity"}]
        self.assertEqual(design_coverage(pairs, plan.method_leads), {"candidate_sessions": 2, "without_lead": 0})

    def test_only_method_assets_with_physical_write_outcomes_supply_a_lead(self):
        for path in ("AGENTS.md", "claude.md", "rules/templates/foo.md", "skills/items/SKILL.md"):
            self.assertEqual(method_change_keys([session("a", path)]), {"fiction:a"})
        for path in ("README.md", "reports/spec.md", "scripts/do.py", ".system/skills/base/SKILL.md",
                     "node_modules/pkg/AGENTS.md", "/tmp/a/templates/x.md"):
            self.assertFalse(method_change_keys([session("a", path)]))
        for where, field in (("session", dict(headless_exec=True)), ("session", dict(is_system_noise=True)),
                             ("session", dict(ownership_status="unverified")),
                             ("turn", dict(actor="agent")), ("turn", dict(possible_text_sources=["agent"])),
                             ("turn", dict(user_text_status="metadata_only")), ("turn", dict(auto_injected=True)),
                             ("step", dict(is_system_injected=True)), ("step", dict(outcome="unknown")),
                             ("step", dict(outcome="error")), ("step", dict(command="npm create foo")),
                             ("step", dict(counting_only_branch=True))):
            row = session("a")
            item = {"session": row, "turn": row["turns"][0], "step": row["turns"][0]["steps"][0]}[where]
            item.update(field)
            self.assertFalse(method_change_keys([row]), field)

    def test_later_read_counts_are_conservative_and_do_not_change_sampling(self):
        a, b = session("a"), session("b", "readme.md")
        records, leads = [a, b], {"fiction:a"}
        self.assertEqual(linked_method_keys(records, telemetry(), leads), leads)
        self.assertIsNone(linked_method_keys(records, {}, leads))
        for patch_ in (dict(object=["file", "/project/other.md"]), dict(reading_session=["fiction", "a"]),
                       dict(read_at="2026-04-08T01:02:00Z"), dict(written_at=None)):
            data = telemetry()
            data["M5"]["codify_to_reuse_conversion"]["evidence"][0].update(patch_)
            self.assertFalse(linked_method_keys(records, data, leads))
        other = deepcopy(b)
        other["account_id"] = "second"
        self.assertFalse(linked_method_keys([a, other], telemetry(), leads))
        base = plan_semantic_sample(records, max_sessions=1)
        linked = plan_semantic_sample(records, max_sessions=1, raw_telemetry=telemetry())
        self.assertEqual(base.session_weights, linked.session_weights)
        self.assertIsNone(base.metadata["method_material"]["later_read_sessions"])
        self.assertEqual(linked.metadata["method_material"]["later_read_sessions"], 1)
        self.assertNotIn("SKILL.md", str(linked.metadata))
        self.assertNotIn("fiction:a", str(linked.metadata))

    def test_marked_and_unmarked_sessions_keep_their_original_weights(self):
        rows = [session(f"row-{i}", "AGENTS.md" if i < 17 else "draft.md") for i in range(43)]
        control = deepcopy(rows)
        for row in control:
            row["turns"][0]["steps"] = []
        for n in (1, 7, 13, 42, 43):
            unmarked = plan_semantic_sample(control, max_sessions=n)
            for k in range(20):
                plan = plan_semantic_sample(rows, max_sessions=n, salt=str(k))
                self.assertEqual(len(plan.selected_sessions), n)
                self.assertEqual(plan.session_weights, plan_semantic_sample(rows[::-1], max_sessions=n, salt=str(k)).session_weights)
                self.assertEqual(set(plan.session_weights.values()), set(unmarked.session_weights.values()))
                self.assertTrue(all(math.isclose(v, 43 / n) for v in plan.session_weights.values()))
                self.assertEqual(plan.session_weights, plan_semantic_sample(control, max_sessions=n, salt=str(k)).session_weights)
                self.assertEqual(plan.metadata["method_material"]["allocation"], "diagnostic_only")
                self.assertEqual(plan.metadata["method_material"]["selected_write_sessions"],
                                 sum(f"fiction:row-{i}" in plan.session_weights for i in range(17)))


class MethodRounding(unittest.TestCase):
    def test_every_point_has_exact_support_under_offset_and_rank_rotations(self):
        from semantic.context_builder import SessionView
        # Session 0 contains both kinds of decision. There are two equal
        # blocks of length 3, two of length 2 and one block of length 1.
        owners, labels, lengths, blocks = {}, {}, {}, {}
        for sub, owner, size in ((0, 0, 3), (0, 1, 3), (1, 0, 2), (1, 1, 2), (1, 2, 1)):
            block = sub, owner
            lengths[block] = size
            for j in range(size):
                uid = f"{sub}-{owner}-{j}"
                owners[uid] = (SessionView("x", str(owner), []), None, None)
                labels[uid] = ["method_design" if sub == 0 else "method_reuse_opportunity"]
                blocks[uid] = block

        def rank(seed, ident):
            if seed.startswith("block|"):
                return (int(ident.split(":")[-1]) + session_rotation) % 2
            return (int(ident[-1]) + point_rotation) % lengths[blocks[ident]]

        n = len(owners)
        with patch("semantic.sampler._rank", rank):
            for quota in range(1, n + 1):
                counts = Counter()
                for offset, session_rotation, point_rotation in product(range(n), range(2), range(6)):
                    picked = _ranked_block_draw(list(owners), quota, offset, owners, "test", "D5-C1", labels)
                    self.assertEqual(len(set(picked)), quota)
                    allocation = Counter(blocks[uid] for uid in picked)
                    for block, size in lengths.items():
                        self.assertLess(abs(n * allocation[block] - quota * size), n)
                    self.assertLess(abs(n * sum(blocks[uid][0] == 0 for uid in picked) - 6 * quota), n)
                    counts.update(picked)
                self.assertEqual(counts, Counter(dict.fromkeys(owners, quota * 12)))

    def test_v6_increasing_seats_keeps_the_old_points_for_equal_blocks(self):
        from semantic.sampler import plan_decision_sample_v6
        pairs = arc_population([["decision_fork"]] * 18)
        for view, record in pairs:
            ep, = record["episodes"]
            ep["u_end"] = 3
            ep["events"] = [{"event_type": "decision_fork", "target": f"choice-{i}",
                             "turn_indices": [i]} for i in (1, 2, 3)]
        selected = set()
        for cap in range(1, 55):
            plan = plan_decision_sample_v6(pairs, max_decisions=cap, salt="held-constant")
            self.assertEqual(len(selected - plan.selected_ids), 0)
            self.assertEqual(len(plan.selected_ids - selected), 1)
            self.assertEqual(plan.metadata["within_block_sampling"], "ranked_prefix_by_block_size")
            selected = plan.selected_ids

    def test_enumerated_expectations_one_start_for_multiple_cells(self):
        for sizes in product((2, 3, 4, 5), repeat=3):
            cells = {(str(i),): (n, i % n + 1, n - 1) for i, n in enumerate(sizes)}
            denominator = math.lcm(*(n // math.gcd(n, m*q) for n, m, q in cells.values()))
            totals = Counter()
            for offset in range(denominator):
                with patch("semantic.sampler.random.Random.randrange", return_value=offset) as draw:
                    chosen = _balanced_counts(cells, "test")
                    draw.assert_called_once_with(denominator)
                totals.update(chosen)
                self.assertLess(abs(sum(chosen.values()) - sum(m*q/n for n, m, q in cells.values())), 1)
                for key, (n, m, q) in cells.items():
                    self.assertLess(abs(chosen[key] - m*q/n), 1)
                    self.assertTrue(0 <= chosen[key] <= m and 0 <= q - chosen[key] <= n - m)
            for key, (n, m, q) in cells.items():
                self.assertEqual(totals[key] * n, denominator * q * m)

    def test_safe_capacity_ordering_for_tiny_and_large_draws(self):
        for narrow, other in (("method_design", "method_reuse_opportunity"),
                              ("review_capacity", "delegation_scope")):
            pairs = arc_population([[narrow]] * 7 + [[other]] * 43)
            for q in (1, 5, 15, 49, 50):
                for salt in range(12):
                    plan = plan_decision_sample(pairs, max_decisions=q, salt=str(salt))
                    counts = plan.metadata["event_coverage"]
                    self.assertLess(abs(counts[narrow]["selected"] - 7*q/50), 1)
                    self.assertEqual(counts[narrow]["selected"] + counts[other]["selected"], q)
                    self.assertEqual(set(plan.episode_weights.values()), {50 / q})


class AutomationExposure(unittest.TestCase):
    def test_standing_automation_is_not_new_human_evidence(self):
        from scripts.check_method_sensitivity import contribution
        for n in (0, 1, 10, 100):
            self.assertEqual(contribution(1, 0, automatic=n),
                             {"observed_pct": 100, "count": 1, "contribution": 4})
        self.assertEqual(contribution(1, 4, automatic=96)["contribution"], 12)
        self.assertEqual(contribution(1, 9, automatic=91)["contribution"], 11)
        self.assertEqual(contribution(0, 0, automatic=100)["observed_pct"], None)

    def test_collapsing_independent_batches_or_crediting_automatic_work_is_not_neutral(self):
        from scripts.check_method_sensitivity import contribution
        self.assertEqual(contribution(0, 8)["contribution"], 10)
        self.assertEqual(contribution(0, 8, grouping="first_adoption")["contribution"], 2)
        self.assertEqual(contribution(1, 0, automatic=100, grouping="count_executions")["contribution"], 10.1)
        self.assertEqual(contribution(5, 0, automatic=100, grouping="count_executions")["contribution"], 10.48)
        self.assertEqual(contribution(5, 0, automatic=100)["contribution"], 20)

    def test_role_caps_reduce_the_influence_of_real_errors_too(self):
        from scripts.check_method_sensitivity import contribution
        self.assertEqual(contribution(5, 100)["contribution"], 10.48)
        self.assertEqual(contribution(5, 100, grouping="cap_roles")["contribution"], 13.85)
        self.assertEqual(contribution(5, 100, adoption_tier="FAIL")["contribution"], 0.95)
        self.assertEqual(contribution(5, 100, grouping="cap_roles", adoption_tier="FAIL")["contribution"], 7.69)
        self.assertEqual(contribution(1, 4), contribution(1, 4, grouping="cap_roles"))
        self.assertEqual(contribution(0, 0), contribution(0, 0, grouping="cap_roles"))
