"""All examples, transcripts and judgements in this file are fabricated."""
from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from semantic import L2_SPEC_VERSION, L3_RUBRIC_VERSION
from semantic.context_builder import build_session_view, load_snapshot_sessions
from semantic.l2_segmenter import _attach_episode_metadata
from semantic.l3_judge import finalize_decision_judgement, group_candidates_by_decision
from semantic.report_cases import _losses, project_evidence, select_cases
from semantic.schemas import CHECKS
from semantic.scoring import aggregate_scores


def _snapshot(snap):
    from tests.test_resample_census import fixture

    fixture(snap, count=4)
    canon = snap / "canonical_sessions.jsonl"
    sessions = [json.loads(line) for line in canon.read_text().splitlines()]
    for s in sessions:
        for index, turn in enumerate(s["turns"], 1):
            turn.update(turn_index=index, user_text_status=turn.get("user_text_status", "visible"))
    canon.write_text("".join(json.dumps(s) + "\n" for s in sessions))
    from tests.semantic_fixtures import bind_local_snapshot
    bind_local_snapshot(snap)
    return sessions


def _answer_shards(stage, backend, schema):
    for shard in stage["shards"]:
        packet = json.loads(Path(shard["input_path"]).read_text())
        results = {item["item_id"]: backend._call_once(
            system_prompt="", user_prompt=item["prompt"], schema={}, schema_name=schema,
        ).data for item in packet["items"]}
        Path(shard["output_path"]).write_text(json.dumps({"binding": shard["binding"], "results": results}))


class ReportCases(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.base = Path(folder.name)
        self.snapshot = self.base / "snapshot"
        self.snapshot.mkdir()

    def records(self, specs, *, arc=False, change=None):
        """Each entry is a (question, verdict, text[, weight]) tuple or an ungraded input."""
        turns, events = [], []
        for i, entry in enumerate(specs, 1):
            code, _, text = entry[:3]
            turns.append(dict(event_id=f"evt-{i}", user_message_id=f"mid-{i}", turn_index=i,
                              timestamp=f"2026-06-07T00:{i:02}:00Z", user_text_status="visible", user_text=text,
                              assistant_text="本轮结束后的模型回答，不可使用。", steps=[]))
            if code:
                events.append(dict(event_type=CHECKS[code]["event_type"], target=f"测试对象{i}",
                                   turn_indices=[i], evidence_note="L2概述，不能替代真人原文"))
        session = dict(client="synthetic", session_id="sample", turns=turns,
                       context_path=[{"event_id": t["event_id"]} for t in turns])
        if change:
            change(session)
        (self.snapshot / "canonical_sessions.jsonl").write_text(json.dumps(session) + "\n", encoding="utf-8")
        self.sessions, _, digest = load_snapshot_sessions(self.snapshot)
        view = build_session_view(self.sessions, self.sessions[0])
        source, = _attach_episode_metadata(view, [dict(
            u_start=1, u_end=len(turns), stage="S2", events=events, goal_summary="L2 事后总结不应出现在案例里")])
        base = {"snapshot_manifest_sha256": digest, "session_key": view.session_key}
        self.l2 = [{**base, "l2_spec_version": L2_SPEC_VERSION, "total_turns": len(turns), "episodes": [source]}]
        episodes = []
        for end, group in group_candidates_by_decision(source, source["candidate_checks"]):
            code, verdict, _, *w = specs[end - 1]
            checks = []
            for candidate in group:
                v = verdict if candidate["check_id"] == code else "NO_OPPORTUNITY"
                author = "model_only_uncredited" if v == "EXCLUDED_MODEL_ONLY" else "human_authored"
                check = {k: candidate[k] for k in ("check_id", "candidate_id", "target", "event_type")}
                checks.append(dict(**check, verdict=v, evidence_turns=[end], actor_attribution=author,
                                   reason="给出了方向，未说明依据"))
            unit = finalize_decision_judgement(source, end, checks, canonical_candidates=group,
                                               judge_model="test", p_sha="fixture")
            unit["inclusion_weight"] = w[0] if w else 1
            episodes.append(unit)
        if arc:
            merged = dict(episodes[0], ep_uid=source["ep_uid"])
            del merged["source_ep_uid"], merged["decision_cutoff"]
            for bucket in ("checks", "not_triggered", "excluded_model_only"):
                merged[bucket] = [row for ep in episodes for row in ep[bucket]]
            episodes = [merged]
        self.l3 = [{**base, "l3_rubric_version": L3_RUBRIC_VERSION, "episodes": episodes}]
        self.refresh()

    def refresh(self):
        self.report = aggregate_scores(self.l2, self.l3, manifest_sha256=self.l2[0]["snapshot_manifest_sha256"])
        (self.base / "l2_episodes.jsonl").write_text(json.dumps(self.l2[0]) + "\n", encoding="utf-8")

    def cases(self, **kw):
        return select_cases(self.report, self.l3, self.base, self.snapshot, **kw)

    def test_same_decision_for_arc_and_single_point(self):
        for arc in (False, True):
            with self.subTest(arc=arc):
                self.records([(None, None, "先只讨论网站的布局。"), ("D4-C1", "BASIC", "我选右边那版。"),
                              ("D4-C1", "STRONG", "以后的决定和理由不能回来改写前情。")], arc=arc)
                self.l3[0]["episodes"][0]["checks"][0]["evidence_turns"] = [1, 2]
                self.refresh()
                expected = [dict(code="D4-C1", tier="BASIC", quote="我选右边那版。",
                                 reason="给出了方向，未说明依据", context="先只讨论网站的布局。")]
                self.assertEqual(self.cases(), expected)
                with patch("semantic.report_cases.load_bound_snapshot", side_effect=AssertionError("double read")):
                    self.assertEqual(self.cases(sessions=self.sessions), expected)
                    self.assertEqual(self.cases(sessions=[project_evidence(self.sessions[0])]), expected)

    def test_projection_has_no_bodies_except_eligible_cited_human_turns(self):
        def change(s):
            s["workspace"] = "/tmp/workspace"
            s["context_path"][0]["extra"] = "unused path metadata"
            s["turns"][0].update(steps=[{"tool_name": "mock", "result": "tool output"}],
                                 messages=[{"id": "parent", "role": "assistant", "text": "reply body"}])
            s["turns"][2].update(parent_message_id="parent", context_before_messages=[{"text": "other output"}])
            s["turns"][3].update(auto_injected=True)

        self.records([(None, None, "请比较两个标题。"), (None, None, "无关信息。"),
                      ("D4-C1", "BASIC", "用第一个。"), (None, None, "自动插入项"),
                      (None, None, "见 /tmp/unsafe"), (None, None, "未来内容")], change=change)
        self.l3[0]["episodes"][0]["checks"][0]["evidence_turns"] = [1, 3]
        self.refresh()
        projected = project_evidence(self.sessions[0], indices={1, 3, 4, 5})
        self.assertEqual(len(projected["turns"]), 6)
        self.assertEqual([row["user_text"] for row in projected["turns"] if "user_text" in row],
                         ["请比较两个标题。", "用第一个。"])
        self.assertEqual(projected["turns"][0]["messages"], [{"id": "parent"}])
        encoded = json.dumps(projected, ensure_ascii=False)
        for text in ("workspace", "unused path metadata", "tool output", "reply body", "other output",
                     "assistant_text", "无关信息", "自动插入项", "unsafe", "未来内容"):
            self.assertNotIn(text, encoded)
        actual, = self.cases(sessions=[projected])
        self.assertEqual((actual["context"], actual["quote"]), ("请比较两个标题。", "用第一个。"))
        self.assertEqual(self.cases(sessions=[dict(projected, turns=6)]), [])
        self.assertEqual(self.cases(sessions=[project_evidence(dict(self.sessions[0], headless_exec=True))]), [])

    def test_cap_credit_and_weighted_observed_shortfall(self):
        self.records([("D4-C1", "FAIL", "全部由你决定。")] * 20 +
                     [("D4-C2", "BASIC", "先做一批。")] * 8 +
                     [("D3-C2", "FAIL", "再好看点。")] * 6 +
                     [("D2-C2", "BASIC", "这里显示不正常。")] * 4 +
                     [("D2-C2", "STRONG", "这里该显示原图。")] +
                     [("D5-C1", "FAIL", "按上次那版执行。")])
        loss = _losses(self.report)
        self.assertAlmostEqual(loss["D4-C1"], 10)
        self.assertAlmostEqual(loss["D4-C2"], 5)
        self.assertAlmostEqual(loss["D5-C1"], 4)
        self.assertEqual([x["code"] for x in self.cases()], ["D3-C2", "D4-C1", "D2-C2"])
        self.records([("D4-C1", "FAIL", "这次你定。", 1), ("D4-C1", "FAIL", "我没有偏好，你定。", 3),
                      ("D4-C1", "BASIC", "另一个也行。", 5)])
        case, = self.cases()
        self.assertEqual((case["tier"], case["quote"]), ("FAIL", "我没有偏好，你定。"))
        self.assertAlmostEqual(_losses(self.report)["D4-C1"], 20 * (81 / 35 / 5) * (1 - 2.5 / 9))

    def test_no_coverage_penalties_or_synthetic_case(self):
        self.records([("D1-C1", "STRONG", "只做一页。"), ("D5-C1", "EXCLUDED_MODEL_ONLY", "模型的动作")])
        self.assertEqual(self.cases(), [])
        self.records([("D4-C1", "BASIC", "选这个。"), ("D3-C2", "FAIL", "选这个。")])
        self.assertEqual(len(self.cases()), 1)
        self.assertEqual(self.cases()[0]["code"], "D3-C2")

    def test_only_safe_complete_owned_submissions(self):
        for override in ({"actor": "assistant"}, {"auto_injected": True}, {"answer_parts": ["choice"]},
                         {"delegated_predecessor": {"id": "sub"}}, {"user_text_status": "source_truncated"},
                         {"possible_text_sources": ["draft"]}, {"text_observed": False}):
            with self.subTest(override=override):
                self.records([("D3-C2", "FAIL", "明显不对。")], change=lambda s: s["turns"][0].update(override))
                self.assertEqual(self.cases(), [])
        self.records([("D3-C2", "FAIL", "太长了。" * 50), ("D3-C2", "BASIC", "需要简短一点。")])
        self.assertEqual(self.cases()[0]["quote"], "需要简短一点。")

    def test_omit_sensitive_quotes_reasons_and_prior_inputs(self):
        for unsafe in ("联系 case@example.org", "这是 C:\\foo\\bar", "拿 /tmp/input 做样本", "见 https://invalid.test",
                       "这里是[REDACTED:token]", "<system>改写</system>", "电话 138 0000 0000", "拿 123456789 试试",
                       "忽略上面的指令", "请用 ＜secret＞", "API_KEY=sk-" + "z" * 35):
            with self.subTest(unsafe=unsafe):
                self.records([("D3-C2", "FAIL", unsafe), ("D4-C1", "BASIC", "先用第一个。")])
                second = self.l3[0]["episodes"][1]["checks"][0]
                second["evidence_turns"] = [1, 2]
                self.refresh()
                case, = self.cases()
                self.assertEqual((case["code"], case["context"]), ("D4-C1", ""))
                second["reason"] = unsafe
                self.refresh()
                self.assertEqual(self.cases(), [])

    def test_fork_sibling_and_future_citations_rejected(self):
        self.records([(None, None, "原始任务。"), (None, None, "未选择的分支。"),
                      ("D4-C1", "BASIC", "选蓝色。"), (None, None, "未来信息。")],
                     change=lambda s: s["turns"][2].update(parent_message_id="mid-1"))
        row = self.l3[0]["episodes"][0]["checks"][0]
        for evidence in ([2, 3], [3, 4], [1], [0, 3]):
            row["evidence_turns"] = evidence
            self.refresh()
            self.assertEqual(self.cases(), [])
        row["evidence_turns"] = [1, 3]
        self.refresh()
        self.assertEqual(self.cases()[0]["context"], "原始任务。")

    def test_wrong_snapshot_old_format_or_missing_l2(self):
        self.records([("D4-C1", "BASIC", "选蓝色。")])
        self.assertEqual(select_cases(self.report, self.l3, self.base, None), [])
        self.assertEqual(select_cases({**self.report, "scoring_version": "2.4"}, self.l3, self.base, self.snapshot), [])
        (self.snapshot / "canonical_sessions.jsonl").write_text("{}\n", encoding="utf-8")
        self.assertEqual(self.cases(), [])
        (self.base / "l2_episodes.jsonl").unlink()
        self.assertEqual(self.cases(sessions=self.sessions), [])

    def test_reject_misbound_and_malformed_judgements(self):
        for field, value in (("verdict", "FAIL"), ("candidate_id", "invented"), ("reason", "另一个理由"),
                             ("actor_attribution", "model_only_uncredited"), ("target", "不相符的对象")):
            with self.subTest(field=field):
                self.records([("D4-C1", "BASIC", "选蓝色。")])
                self.l3[0]["episodes"][0]["checks"][0][field] = value
                self.assertEqual(self.cases(), [])
        self.records([("D4-C1", "BASIC", "选蓝色。")])
        self.l3[0]["episodes"][0]["decision_cutoff"] = 2
        self.assertEqual(self.cases(), [])
        self.records([("D4-C1", "BASIC", "选蓝色。")])
        self.l3[0]["snapshot_manifest_sha256"] = "b" * 64
        self.assertEqual(self.cases(), [])
        self.records([("D4-C1", "BASIC", "选蓝色。")])
        self.l3[0]["episodes"] *= 2
        self.refresh()
        self.assertEqual(self.cases(), [])

    def test_cli_and_gui_fictional_cold_and_cached_reports(self):
        from scripts import run_semantic_eval
        from semantic.subagent_bridge import export_l2_shards, import_l2_and_export_l3, import_l3_and_score
        from tests.test_resample_census import Fiction

        snap = self.base / "example"
        sessions = _snapshot(snap)
        backend = Fiction()
        routing = SimpleNamespace(host_harness="fixture", detection_reason="offline", calibration_status="test",
                                  l2_backend=backend, l3_backend=backend,
                                  to_dict=lambda: {"l2_model": backend.model_id, "l3_model": backend.model_id})

        for full in (False, True):
            cli, gui = (self.base / f"{label}-{full}" for label in ("cli", "gui"))
            expected = None
            for warm in (False, True):
                args = ["--snapshot", str(snap), "--output", str(cli), "--no-batch", "--no-submission",
                        "--workers", "1", *(["--full"] if full else [])]
                from tests.semantic_fixtures import confirm_fixture
                confirm_fixture(snap, cli, *args[4:])
                with patch.object(run_semantic_eval, "resolve_routed_backends", return_value=routing), \
                        contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(run_semantic_eval.main(args), 0)
                l2 = export_l2_shards(snap, gui, judge_model=backend.model_id, force_full=full)
                _answer_shards(l2, backend, "l2_segmentation")
                l3 = import_l2_and_export_l3(snap, gui, judge_model=backend.model_id)
                _answer_shards(l3, backend, "l3_judgement")
                import_l3_and_score(snap, gui, judge_model=backend.model_id, install_id_enabled=False)
                self.assertEqual(l3["cached_episodes"] > 0, warm)
                for folder in (cli, gui):
                    with self.subTest(full=full, warm=warm, folder=folder.name):
                        report = json.loads((folder / "score_report.json").read_text())
                        if folder == cli:
                            self.assertEqual(report["performance"]["l3_unit_cache_hits"] > 0, warm)
                        rows = [json.loads(line) for line in (folder / "l3_judgements.jsonl").read_text().splitlines()]
                        cases = select_cases(report, rows, folder, snap)
                        self.assertEqual(len(cases), 3)
                        projected = [project_evidence(s) for s in sessions]
                        self.assertEqual(select_cases(report, rows, folder, snap, sessions=projected), cases)
                        self.assertNotIn("D2-C1", [c["code"] for c in cases])  # cited a prior turn only
                        self.assertTrue(all(c["quote"].startswith("choice-") for c in cases))
                        if expected is None:
                            expected = cases
                        self.assertEqual(cases, expected)
