import json
import re
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from scripts.build_report import _compute_breakdowns, render_html
from semantic.subagent_bridge import preflight_snapshot
from semantic.scoring import aggregate_scores, render_profile_markdown


class RevisedReportDisplayTests(unittest.TestCase):
    def test_launch_and_guides_use_agent_in_prose(self):
        root = Path(__file__).resolve().parents[1]
        pages = [root / name for name in ("README.md", "AGENTS.md", "CLAUDE.md", "VERSIONING.md")]
        pages.extend((root / "docs").glob("*.md"))
        pages.extend((root / "skills" / "else-human-bench").rglob("*.md"))
        for page in pages:
            with self.subTest(page=page.name):
                # Links, commands, source IDs and protocol literals must remain exact.
                copy = re.sub(r"```[\s\S]*?```|`[^`\n]*`|\]\([^)]*\)", "", page.read_text(encoding="utf-8"))
                self.assertNotRegex(copy, r"(?i)\b(codex|claude code|cursor|antigravity|harnesses?)\b")
                self.assertNotRegex(copy, r"\bAgent[s]?\b")
        self.assertIn("把下面这句话发给你的 agent。", pages[0].read_text(encoding="utf-8"))

    def test_empty_local_history_message_is_product_neutral(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            for has_snapshot in (False, True):
                if has_snapshot:
                    (root / "canonical_sessions.jsonl").write_text("")
                    (root / "raw_telemetry.json").write_text("{}")
                result = preflight_snapshot(root)
                self.assertEqual(result["readiness_status"], "empty_or_web_only")
                message = result["friendly_message_zh"]
                self.assertIn("agent", message)
                self.assertNotRegex(message, r"Agent|Codex|Claude|Cursor|Antigravity")

    def test_html_preserves_source_keys_but_uses_neutral_labels(self):
        clients = ["codex", "claude_code", "antigravity_app"]
        records = [{"session_key": [client, "s"], "episodes": [
            {"ep_uid": str(i), "checks": [{"check_id": "D1-C1", "verdict": "STRONG"}]}]}
            for i, client in enumerate(clients)]
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "score_report.json").write_text(json.dumps(aggregate_scores([], records)))
            for file in ("l2_episodes.jsonl", "l3_judgements.jsonl"):
                (root / file).write_text("".join(json.dumps(row) + "\n" for row in records))
            data = _compute_breakdowns(root, None)
        self.assertEqual({row["client"]: row["label"] for row in data["clients"]},
                         {"antigravity_app": "agent 1", "claude_code": "agent 2", "codex": "agent 3"})
        page = render_html(data)
        self.assertNotRegex(page, r"(?i)codex|claude[ _]code|antigravity")
        for i in range(1, 4):
            self.assertIn(f"<td>agent {i}</td>", page)

    def test_sampling_version_is_shown_only_when_recorded(self):
        cases = [
            (None, "抽样口径未记录"),
            ({"max_sessions": 100, "stratification": ["month", "depth_bucket"]}, "抽样口径未记录"),
            ({"sampling_design_version": 2}, "抽样口径 v2"),
        ]
        for sampling, label in cases:
            with self.subTest(sampling=sampling):
                report = aggregate_scores([], [], sampling_meta=sampling)
                page = render_html({"report": report, "card": {}, "clients": [], "months": [], "cond_deleg": {}})
                self.assertIn(label, page)
                self.assertIn(label, render_profile_markdown(report))

    def test_missing_raw_score_is_distinct_from_observed_zero(self):
        episodes = [
            {"ep_uid": f"d4-{index}", "checks": [{"check_id": "D4-C1", "verdict": "STRONG"}]}
            for index in range(3)
        ] + [
            {"ep_uid": f"d3-{index}", "checks": [{"check_id": "D3-C1", "verdict": "FAIL"}]}
            for index in range(8)
        ]
        report = aggregate_scores([], [{"session_key": ["codex", "fictional"], "episodes": episodes}])
        page = render_html({
            "report": report, "card": {}, "clients": [], "months": [], "cond_deleg": {},
        })
        self.assertIn("样本不足（有效题 3.0/8）", page)
        self.assertIn('<span class="dim-score">0.0%</span>', page)
        self.assertIn("样本进度折算综合分", page)
        self.assertNotIn('<div class="scale-ticks">', page)

    def test_l3_coverage_reports_the_recorded_sampling_unit(self):
        for unit, label in ((None, "工作弧"), ("work_arc", "工作弧"), ("decision_point", "决策点")):
            with self.subTest(unit=unit):
                episodes = {"total_episodes": 12, "eligible_episodes": 10, "selected_episodes": 8,
                            "completed_episodes": 7}
                if unit is not None:
                    episodes["unit"] = unit
                report = aggregate_scores(
                    [], [], sampling_meta={"episodes": episodes},
                    execution_meta={"l3_selected_episodes": 8, "l3_completed_episodes": 7,
                                    "l3_failed_episodes": 1},
                )
                page = render_html({"report": report, "card": {}, "clients": [], "months": [], "cond_deleg": {}})
                for output in (page, render_profile_markdown(report)):
                    self.assertIn(f"可评{label}", output)
                    self.assertIn(f"L3 失败 1 个{label}", output)
