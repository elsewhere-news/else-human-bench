"""Synthetic report projections. No transcripts, model calls or file I/O."""
from copy import deepcopy
import json
import unittest

from metrics.m_layer import compute
from semantic.report_data import build_report_data, project_session
from semantic.scoring import aggregate_scores
from tests.test_metrics import HOME, session, step, turn, usage


def fixture():
    # Both sources use the same internal session id. A crosses a month at UTC+8,
    # and its native usage already includes turn-level usage.
    a = session("private-session",
                turn(0, step(0, write=["notes.md", "another.md", "ui.tsx"]),
                     step(0, write=["notes.md"]), text="private-question", usage=usage(20, 0, 0, 0)),
                turn(31 * 86400, step(0, state="error", write=["failed.py"])),
                client="private-client-a", account_id="private-account", usage=usage(50, 0, 0, 0))
    b = session("private-session",
                turn(31 * 86400 - 1, step(1, material_objects=[
                    {"id": "private-doc", "kind": "table", "action": "write"}]), usage=usage(10, 0, 0, 0)),
                client="private-client-b", unallocated_usage=usage(5, 0, 0, 0))
    c = session("private-third", turn(33 * 86400), client=b["client"])
    rows = [a, b, c]
    raw, card = compute(rows, home=HOME)
    l2 = [{"session_key": [s["client"], s["session_id"]], "episodes": [
        {"u_start": 1, "u_end": len(s["turns"]), "goal_summary": "private-summary"}]} for s in [a, b]]
    l3 = []
    for i, (check, verdict, weight) in enumerate([("D1-C1", "STRONG", 1), ("D1-C1", "FAIL", 3)]):
        l3.append({"session_key": l2[i]["session_key"], "episodes": [
            {"ep_uid": f"private-id-{i}", "inclusion_weight": weight, "checks": [
                {"check_id": check, "verdict": verdict, "target": "/private-target", "reason": "private-note"}]}]})
    report = aggregate_scores(l2, l3, sampling_meta={
        "sampling_design_version": 7, "total_snapshot_sessions": 3, "sampled_sessions": 2, "filtered_run": True,
        "episodes": {"unit": "decision_point", "eligible_episodes": 8, "selected_episodes": 2,
                     "completed_episodes": 2}})
    return {"report": report, "card": card, "sessions": rows, "materials": raw["M3"]["material_session_counts"],
            "l2": l2, "l3": l3, "timezone": "Asia/Shanghai"}


class ReportDataTests(unittest.TestCase):
    def test_full_snapshot_usage_and_sampled_judgements_have_different_denominators(self):
        data = fixture()
        before = deepcopy(data)
        out = build_report_data(data)
        self.assertEqual(data, before)
        self.assertEqual((out["sessions"], out["turns"], out["days"], out["tokens"]), (3, 4, 3, 65))
        self.assertEqual((out["start"], out["end"]), ("2026-01-01", "2026-02-03"))
        self.assertTrue(out["monthlyMaterials"])
        jan, feb = out["months"]
        self.assertEqual([jan["month"], feb["month"]], ["2026-01", "2026-02"])
        self.assertEqual([jan["days"], feb["days"]], [1, 2])
        self.assertEqual([jan["sessions"], feb["sessions"]], [1, 2])
        self.assertEqual([jan["turns"], feb["turns"]], [2, 2])
        self.assertEqual([jan["score"], feb["score"]], [100, 0])
        self.assertEqual(jan["materials"]["docs_content"], 1)
        self.assertEqual(jan["materials"]["frontend_ui"], 1)
        self.assertEqual(jan["materials"]["backend_code"], 0)
        self.assertEqual(feb["materials"]["data_tables"], 1)
        for category, value in out["materials"].items():
            self.assertEqual(sum(m["materials"][category] for m in out["months"]), value)
        self.assertEqual([a["name"] for a in out["byagent"]], ["agent 1", "agent 2"])
        for grouping in (out["months"], out["byagent"]):
            self.assertEqual(sum(r["tokens"] for r in grouping), 65)
            self.assertEqual(sum(r["sessions"] for r in grouping), 3)
            self.assertEqual(sum(r["sampled"] for r in grouping), 2)
            self.assertEqual(sum(r["n"] for r in grouping), 2)
        self.assertEqual(out["checks"]["D1-C1"]["weighted"], [.25, 0, .75])
        self.assertEqual(out["checks"]["D1-C1"]["score"], 25)
        self.assertEqual(out["coverage"]["unit"], "decision_point")
        self.assertEqual(out["coverage"]["failed"], 0)
        self.assertTrue(out["coverage"]["filtered"])
        self.assertEqual(out["samplingVersion"], 7)
        self.assertEqual(out, build_report_data({**data, "sessions": [project_session(s) for s in data["sessions"]]}))

    def test_monthly_totals_need_matching_m3_and_reliable_dates(self):
        data = fixture()
        data["timezone"] = "UTC"
        out = build_report_data(data)
        self.assertEqual(out["months"][0]["score"], 25)
        self.assertEqual(out["months"][1]["n"], 0)
        self.assertIsNone(out["months"][1]["score"])
        self.assertIsNone(out["months"][1]["tokens"])
        data["materials"]["docs_content"] += 1
        out = build_report_data(data)
        self.assertFalse(out["monthlyMaterials"])
        self.assertTrue(all(m["materials"] is None for m in out["months"]))
        self.assertEqual(out["materials"]["docs_content"], 2)
        data["sessions"][0]["started_at"] = None
        out = build_report_data(data)
        self.assertEqual(out["months"], [])
        self.assertEqual(len(out["byagent"]), 2)

    def test_no_source_text_even_in_extra_fields_or_numeric_slots(self):
        data = fixture()
        data["card"]["使用规模"]["实际观测首末日期"] = ["private-date", "2026-02-03"]
        data["card"]["积累与复用"]["维护的独立材料数"] = "private-number"
        data["report"]["checks"]["private-field"] = {"score_pct": 100}
        data["report"]["l3_rubric_version"] = "private-version"
        data["materials"]["private-material"] = 9
        data["clients"] = [{"label": "private-client"}]
        out = build_report_data(data)
        self.assertIsNone(out["start"])
        self.assertIsNone(out["maintained"])
        self.assertIsNone(out["rubricVersion"])
        payload = json.dumps(out, ensure_ascii=False, allow_nan=False)
        for text in ("private-", HOME, "another.md", "ui.tsx", "steps", "session_key", "my-account"):
            self.assertNotIn(text, payload)

    def test_sample_only_sources_and_missing_metrics_do_not_masquerade_as_population(self):
        data = fixture()
        out = build_report_data({k: data[k] for k in ("report", "l2", "l3")})
        self.assertEqual(out["months"], [])
        self.assertEqual(out["sessions"], 3)
        self.assertEqual(out["byagent"][0]["sampled"], 1)
        for k in ("sessions", "turns", "tokens"):
            self.assertIsNone(out["byagent"][0][k])
        self.assertIsNone(out["avgSteps"])
        self.assertIsNone(out["reused"])
        self.assertTrue(all(m is None for m in out["materials"].values()))

    def test_zero_coverage_gaps_and_quiet_sources(self):
        report = aggregate_scores([], [], execution_meta={
            "l2_requested_sessions": 2, "l2_completed_sessions": 0,
            "l3_selected_episodes": 3, "l3_completed_episodes": 1})
        data = {"report": report, "card": {
            "使用规模": {"已记录的总 Token": 0, "工具使用会话数": {"记录不足": 1}},
            "指令与执行": {"完整运行的每条真人输入平均步数": 0, "完整运行的最多步数": 0},
            "积累与复用": {"维护的独立材料数": 0, "后来被其他会话读取或调用的独立材料数": 0}},
            "materials": dict.fromkeys(fixture()["materials"], 0)}
        out = build_report_data(data)
        self.assertIsNone(out["score"])
        self.assertEqual(out["coverage"]["l2Failed"], 2)
        self.assertEqual(out["coverage"]["failed"], 2)
        self.assertTrue(out["coverage"]["executionDegraded"])
        self.assertTrue(all(v is None for v in out["materials"].values()))
        data["card"]["使用规模"]["工具使用会话数"]["记录不足"] = 0
        out = build_report_data(data)
        self.assertTrue(all(v == 0 for v in out["materials"].values()))
        for k in ("avgSteps", "maxSteps", "tokens", "maintained", "reused"):
            self.assertEqual(out[k], 0)
        self.assertIsNone(out["concurrent"])
        self.assertIsNone(out["usd"])

    def test_cap_single_question_low_coverage_and_historical_inventory(self):
        def episode(i, code, verdict):
            return {"ep_uid": str(i), "checks": [{"check_id": code, "verdict": verdict}]}
        episodes = [episode(i, "D4-C1", "STRONG") for i in range(16)]
        episodes += [episode(16 + i, "D4-C2", "FAIL") for i in range(8)]
        episodes += [episode(24 + i, "D2-C1", "FAIL") for i in range(8)]
        episodes += [episode(32 + i, "D1-C1", "STRONG") for i in range(5)]
        report = aggregate_scores([], [{"session_key": ["fake", "a"], "episodes": episodes}])
        dims = build_report_data({"report": report})["dims"]
        self.assertEqual(dims["D4"]["weighted"], [.5, 0, .5])
        self.assertEqual(dims["D4"]["score"], 50)
        self.assertEqual(dims["D4"]["scope"], "both")
        self.assertEqual(dims["D2"]["score"], 0)
        self.assertIsNone(dims["D1"]["score"])
        self.assertEqual(dims["D1"]["credit"], 100)
        self.assertIsNone(dims["D5"]["score"])
        self.assertEqual(dims["D5"]["credit"], 0)
        report["checks"].pop("D4-C2")
        report.update(l3_rubric_version="3.1", scoring_version="4.0")
        legacy = build_report_data({"report": report})
        self.assertNotIn("D4-C2", legacy["checks"])
        self.assertEqual(legacy["dims"]["D4"]["scope"], "legacy")
        self.assertEqual(legacy["rubricVersion"], "3.1")
        self.assertEqual(legacy["scoringVersion"], "4.0")
        self.assertEqual(legacy["coverage"]["unit"], "work_arc")

    def test_attribution_and_duplicate_guard_apply_to_breakdowns(self):
        data = fixture()
        rows = data["l3"][0]["episodes"][0]["checks"]
        rows.extend([dict(rows[0], verdict="BASIC"), dict(rows[0], verdict="FAIL",
                     actor_attribution="model_only_uncredited", target="excluded")])
        data["report"] = aggregate_scores(data["l2"], data["l3"])
        out = build_report_data(data)
        self.assertEqual(out["byagent"][0]["n"], 1)
        self.assertEqual(out["byagent"][0]["score"], 50)
        self.assertEqual(out["coverage"]["excluded"], 1)
