"""Fictional client / receiver contract for the split D4 inventory."""
from copy import deepcopy
import json
from pathlib import Path
import unittest

from scripts.build_report import render_html
from semantic.l2_segmenter import _attach_episode_metadata
from semantic.context_builder import SessionView, TurnView
from semantic.research_contract import validate_research_submission
from semantic.scoring import aggregate_scores, render_profile_markdown
from semantic.sampler import DEFAULT_MAX_SESSIONS, SAMPLING_DESIGN_VERSION, plan_decision_sample, plan_episode_sample
from semantic.schemas import NEW_EVENT_TYPES, CHECKS
from semantic.submission import build_research_submission, render_submission_preview

FIXTURE = Path(__file__).parent / "fixtures/research/supervision.json"


def fictional_records():
    # The two D4 checks have a 2:1 difference in raw count, equal capped influence.
    blueprint = [
        ("framing_request", 4, ("BASIC", "STRONG")), ("constrained_change", 4, ("STRONG",)),
        ("unverified_claim_or_tradeoff", 4, ("STRONG",)), ("external_fault_report", 4, ("BASIC",)),
        ("agent_drift_or_stall", 4, ("BASIC",)), ("verification_design", 4, ("STRONG",)),
        ("delivery_or_release_gate", 4, ("BASIC", "STRONG")), ("revision_feedback", 4, ("BASIC",)),
        ("decision_fork", 16, ("STRONG",)), ("delegation_scope", 6, ("FAIL",)),
        ("review_capacity", 2, ("FAIL",)), ("method_design", 4, ("STRONG",)),
        ("method_reuse_opportunity", 4, ("BASIC",)), ("cross_session_handoff", 8, ("BASIC",)),
    ]
    pairs, l3 = [], []
    for event, n, tiers in blueprint:
        for _ in range(n):
            view = SessionView("local_export", f"id-{len(pairs)}", [
                TurnView(1, "id", None, "Private fixture.", "complete", "scorable")])
            ep, = _attach_episode_metadata(view, [dict(stage="S2", u_start=1, u_end=1, events=[
                {"event_type": event, "target": "never-export", "turn_indices": [1]}])])
            pairs.append((view, {"session_key": view.session_key, "episodes": [ep]}))
            checks = []
            for item, level in zip(ep["candidate_checks"], tiers, strict=True):
                checks.append({**item, "verdict": level, "actor_attribution": "human_authored",
                               "evidence_turns": [1], "reason": "not-for-export"})
            l3.append({"session_key": view.session_key, "episodes": [
                {"ep_uid": ep["ep_uid"] + "/decision/1", "checks": checks, "decision_cutoff": 1}]})
    return pairs, l3


def fictional_submission():
    pairs, l3 = fictional_records()
    l2 = [s for _, s in pairs]
    plan = plan_decision_sample(pairs)
    n = len(pairs)
    metadata = {"sampling_design_version": SAMPLING_DESIGN_VERSION, "max_sessions": DEFAULT_MAX_SESSIONS,
                "sampled_sessions": n,
                "completed_sessions": n, "total_snapshot_sessions": n, "total_scorable_sessions": n,
                "episodes": {**plan.metadata, "completed_episodes": n}}
    report = aggregate_scores(l2, l3, sampling_meta=metadata, episode_weights=plan.episode_weights)
    submission = build_research_submission(
        report, l2, l3, raw_telemetry={"M1": {"sessions_total": n, "human_turns_total": n}},
        submission_id="c53c267b-8f94-4759-8289-0123456789ab")
    submission["submission_meta"]["os_family"] = "other"
    return report, submission


class SupervisionContract(unittest.TestCase):
    def test_exact_new_inventory_and_capped_influence(self):
        report, example = fictional_submission()
        # The shared v6 fixture remains a coverage check for the previous receiver.
        expected = json.loads(FIXTURE.read_text())
        validate_research_submission(expected)
        expected["submission_meta"]["bench_versions"]["sampling_design_version"] = 7
        expected["capability_profile"]["coverage"]["sampling"]["max_sessions"] = 260
        self.assertEqual(example, expected)
        profile = example["capability_profile"]
        self.assertEqual(set(profile["checks"]), set(CHECKS))
        self.assertEqual(profile["checks"]["D4-C1"]["strong"], 16)
        self.assertEqual(profile["checks"]["D4-C2"]["fail"], 8)
        self.assertAlmostEqual(profile["dimensions"]["D4"]["effective_n"], 64 / 3)
        self.assertEqual(profile["dimensions"]["D4"]["raw_score_pct"], 50)
        self.assertEqual(profile["event_type_counts"]["review_capacity"], 2)
        actions = report["action_evidence"]
        self.assertEqual([actions["review_capacity"][k] for k in ("eligible", "selected", "n", "sessions", "fail")],
                         [2, 2, 2, 2, 2])
        self.assertEqual(actions["delivery_or_release_gate"]["n"], 4)
        self.assertEqual(actions["verification_design"]["n"], 4)
        self.assertEqual(actions["method_design"]["strong"], 4)
        for forbidden in ("action_evidence", "event_coverage", "Private fixture", "not-for-export", "never-export"):
            self.assertNotIn(forbidden, json.dumps(example))
        self.assertIn("13 题", render_submission_preview(example))
        for text in (render_profile_markdown(report),
                     render_html({"report": report, "card": {}, "clients": [], "months": [], "cond_deleg": {}})):
            for label in ("D4-C2", "具体选择的证据", "审阅负荷与工作量安排", "事前设计检查"):
                self.assertIn(label, text)

    def test_different_actions_in_work_arc_or_decision_mode_have_same_counting_units(self):
        pairs, _ = fictional_records()
        old = plan_episode_sample(pairs).metadata["event_coverage"]
        new = plan_decision_sample(pairs).metadata["event_coverage"]
        self.assertEqual(old, new)
        self.assertEqual(old["framing_request"], {"eligible": 4, "selected": 4})
        self.assertEqual(old["delivery_or_release_gate"], {"eligible": 4, "selected": 4})
        self.assertEqual(old["review_capacity"], {"eligible": 2, "selected": 2})

    def test_every_returned_question_has_a_trigger_even_if_excluded(self):
        # Every trigger in this fixture is used. One framing_request supports
        # both D1-C1 and D1-C2, and the release gate supports D3-C1 and D3-C3.
        original = json.loads(FIXTURE.read_text())
        validate_research_submission(original)
        for code, rule in CHECKS.items():
            fields = ["excluded_model_only"]
            if rule["conditional"]:
                fields.append("not_triggered_count")
            for field in fields:
                with self.subTest(code=code, field=field):
                    record = deepcopy(original)
                    record["capability_profile"]["checks"][code][field] += 1
                    with self.assertRaisesRegex(ValueError, rf"triggering events at checks\.{code}$"):
                        validate_research_submission(record)

    def test_real_counts_limit_each_alternative_route_regardless_of_weights(self):
        original = json.loads(FIXTURE.read_text())
        for code, missing in (
            ("D3-C1", ("verification_design",)),
            ("D4-C2", ("delegation_scope",)),
            ("D4-C2", ("review_capacity",)),
            ("D4-C2", ("delegation_scope", "review_capacity")),
            ("D5-C1", ("method_design",)),
            ("D5-C1", ("method_reuse_opportunity",)),
            ("D5-C1", ("method_design", "method_reuse_opportunity")),
        ):
            with self.subTest(code=code, missing=missing):
                record = deepcopy(original)
                profile = record["capability_profile"]
                for field in ("event_type_counts", "event_arc_counts",
                              "weighted_event_type_counts", "weighted_event_arc_counts"):
                    for name in missing:
                        profile[field][name] = 0
                with self.assertRaisesRegex(ValueError, rf"triggering events at checks\.{code}$"):
                    validate_research_submission(record)

        record = deepcopy(original)
        profile = record["capability_profile"]
        for prefix in ("", "weighted_"):
            profile[prefix + "event_type_counts"].update(delegation_scope=9, review_capacity=0)
            profile[prefix + "event_arc_counts"].update(delegation_scope=2, review_capacity=0)
        # Nine L2 events on two arcs can supply eight sampled/merged results.
        # The joint L3 weight can exceed the L2 session weight.
        profile["checks"]["D4-C2"].update(weighted_fail=16, weight_sq_sum=32)
        validate_research_submission(record)
        # Raw support falls to seven while the weighted count stays high.
        profile["event_type_counts"]["delegation_scope"] = 7
        profile["weighted_event_type_counts"]["delegation_scope"] = 80
        with self.assertRaisesRegex(ValueError, r"triggering events at checks\.D4-C2$"):
            validate_research_submission(record)

    def test_legacy_and_partial_runs_also_require_observed_triggers(self):
        for version, score_version in (("3.0", "3.0"), ("3.1", "4.1")):
            with self.subTest(version=version):
                record = json.loads((FIXTURE.parent / "execution_degraded.json").read_text())
                record["submission_meta"]["bench_versions"].update(
                    l2_spec_version=version, l3_rubric_version=version, scoring_version=score_version)
                profile = record["capability_profile"]
                if score_version == "4.1":
                    profile["dimensions"]["D4"]["credit_score_pct"] = 100
                validate_research_submission(record)  # 12 triggers, 7 results, 5 failures.
                for group in ("event_type_counts", "event_arc_counts",
                              "weighted_event_type_counts", "weighted_event_arc_counts"):
                    profile[group]["decision_fork"] = 0
                with self.assertRaisesRegex(ValueError, r"triggering events at checks\.D4-C1$"):
                    validate_research_submission(record)

    def test_export_refuses_stale_scoring_totals_after_removing_a_trigger(self):
        pairs, l3 = fictional_records()
        l2 = [record for _, record in pairs]
        report = aggregate_scores(l2, l3)
        for record in l2:
            for ep in record["episodes"]:
                ep["events"] = [e for e in ep["events"] if e["event_type"] != "delegation_scope"]
        with self.assertRaisesRegex(ValueError, r"triggering events at checks\.D4-C2$"):
            build_research_submission(report, l2, l3, raw_telemetry={"M1": {}})

    def test_forbid_partially_upgraded_packages(self):
        sample = json.loads(FIXTURE.read_text())
        for group in ("event_type_counts", "weighted_event_type_counts", "event_arc_counts", "weighted_event_arc_counts"):
            for code in NEW_EVENT_TYPES:
                payload = deepcopy(sample)
                del payload["capability_profile"][group][code]
                with self.assertRaises(ValueError):
                    validate_research_submission(payload)
        bad = deepcopy(sample)
        del bad["capability_profile"]["checks"]["D4-C2"]
        with self.assertRaises(ValueError):
            validate_research_submission(bad)
        for field, val in (("l2_spec_version", "3.1"), ("l3_rubric_version", "3.1"), ("scoring_version", "4.0")):
            payload = deepcopy(sample)
            payload["submission_meta"]["bench_versions"][field] = val
            with self.assertRaises(ValueError):
                validate_research_submission(payload)
        old = json.loads((FIXTURE.parent / "complete.json").read_text())
        old["capability_profile"]["checks"]["D4-C2"] = sample["capability_profile"]["checks"]["D4-C2"]
        with self.assertRaises(ValueError):
            validate_research_submission(old)
        tampered = deepcopy(sample)
        tampered["capability_profile"]["dimensions"]["D4"]["raw_score_pct"] = 66.67
        with self.assertRaises(ValueError):
            validate_research_submission(tampered)

    def test_infeasible_tier_moments_cannot_hide_behind_a_plausible_overall_weight(self):
        sample = json.loads(FIXTURE.read_text())
        for values, why in (
            (dict(strong=15, basic=1, weighted_strong=15.999, weighted_basic=0.001), "tier weight"),
            (dict(strong=8, basic=8, weighted_strong=20, weighted_basic=12, weight_sq_sum=64), "tier moments"),
            (dict(strong=8, basic=8, weighted_strong=16, weighted_basic=16, weight_sq_sum=200), "tier moments"),
        ):
            payload = deepcopy(sample)
            payload["capability_profile"]["checks"]["D4-C1"].update(values)
            with self.assertRaisesRegex(ValueError, why):
                validate_research_submission(payload)
