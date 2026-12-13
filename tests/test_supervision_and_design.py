"""Offline contracts for human decision timing. All content is invented."""
import copy
import json
from pathlib import Path
import tempfile
import unittest

from parsers.antigravity import read_discovered, split_desktop_input
from scripts.validate_decision_boundaries import measure, packet, samples
from semantic.candidates import build_candidate_checks
from semantic.context_builder import (
    PriorEvidence, SessionView, TurnView, build_session_view, load_snapshot_sessions, render_turn_block,
)
from semantic.l2_segmenter import (
    L2_SYSTEM_PROMPT, _attach_episode_metadata, _render_window_prompt, valid_l2_episodes,
)
from semantic.l3_judge import L3_SYSTEM_PROMPT, _decision_inputs, _prepare_decision_input
from semantic.sampler import plan_decision_sample
from semantic.schemas import CHECKS, EVENT_TO_CHECKS, EVENT_TYPES, validate_l3_output
from semantic.subagent_bridge import _l3_items, _worker_guide


def choice(n, text, **fields):
    return TurnView(n, f"turn-{n}", None, text, "complete", "scorable", **fields)


def event(name, *turns, target="job"):
    return dict(event_type=name, turn_indices=list(turns), target=target)


def arc(stage, start, end, *events):
    return dict(stage=stage, u_start=start, u_end=end, events=list(events))


class SupervisoryChoices(unittest.TestCase):
    def test_same_rules_and_event_names_in_both_entrypoints(self):
        self.assertEqual((len(CHECKS), len(EVENT_TYPES)), (13, 14))
        self.assertEqual(set(EVENT_TO_CHECKS), set(EVENT_TYPES))
        self.assertIn(L2_SYSTEM_PROMPT, _worker_guide("l2"))
        self.assertIn(L3_SYSTEM_PROMPT, _worker_guide("l3"))
        for kind in EVENT_TYPES:
            self.assertIn(f"   - {kind}：", L2_SYSTEM_PROMPT)
        self.assertEqual(EVENT_TO_CHECKS["verification_design"], ("D3-C1",))
        self.assertEqual(EVENT_TO_CHECKS["delivery_or_release_gate"], ("D3-C1", "D3-C3"))
        self.assertEqual(EVENT_TO_CHECKS["decision_fork"], ("D4-C1",))
        self.assertEqual(EVENT_TO_CHECKS["review_capacity"], ("D4-C2",))
        self.assertEqual(EVENT_TO_CHECKS["delegation_scope"], ("D4-C2",))

    def test_gui_output_contract_reuses_event_and_evidence_rules(self):
        rules, contract = _worker_guide("l2").split("## 分片执行与输出契约")
        self.assertIn(f"第 2 至 4 节列出的 {len(EVENT_TYPES)} 类事件", contract)
        self.assertIn("原话摘录、概括和长度要求见第 2 节", contract)
        self.assertIn("2–28 字", rules)
        self.assertIn("其余事件不超过 18 字概括", rules)
        self.assertNotIn("证据说明不超过 18 字", contract)
        self.assertIn("`review_capacity` 的两处原话按第 3 节分别填写", contract)

    def test_routing_contrasts_have_exactly_the_expected_opportunities_when_labelled(self):
        cases = list(samples())
        self.assertEqual(len(cases), 190)
        self.assertEqual({p for p, _ in cases},
                         {"development", "holdout", "transfer", "premises", "joint", "edges", "methods"})
        self.assertEqual({cid for _, case in cases for _, cid, _ in case["expect"]}, set(CHECKS))
        for _, case in cases:
            with self.subTest(case=case["id"]):
                view, ep = packet(case)
                cands = build_candidate_checks(view, ep)
                for et, cid, _ in case["expect"]:
                    matching = [c for c in cands if c["event_type"] == et and c["check_id"] == cid]
                    self.assertEqual(len(matching), 1)
                    self.assertEqual(matching[0]["event_turn_indices"], [len(view.turns)])
                for _, _, prompt, _ in _decision_inputs(view, ep, cands):
                    self.assertIn(case["choice"], prompt)
                    self.assertNotIn(case["id"], prompt)
                    self.assertNotIn("expected_verdicts", prompt)
        counts = measure([dict(id="fake", expect=[["decision_fork", "D4-C1", "BASIC"]],
                               absent=["delegation_scope"], events=["decision_fork", "decision_fork", "delegation_scope"],
                               tiers={"D4-C1": "BASIC"}), {"error": "rate-limited"}])
        self.assertEqual((counts["incomplete"], counts["false_positive"], counts["duplicate_labels"]), (1, 1, 1))
        self.assertEqual((counts["labelled"], counts["correct"], counts["exact_opportunities"]), (1, 1, 0))

    def test_an_incomplete_case_stays_in_the_evaluation_denominators(self):
        counts = measure([dict(id="missing", error="paused", absent=["decision_fork"],
                               expect=[["review_capacity", "D4-C2", "FAIL"]])])
        for key in ("cases", "incomplete", "required", "forbidden", "labelled", "review_capacity_cases",
                    "unassessed_required", "unassessed_forbidden", "unassessed_labels"):
            self.assertEqual(counts[key], 1)
        self.assertEqual(counts.get("false_positive", 0), 0)

    def test_direction_and_supervision_are_distinct_choices_at_one_cutoff(self):
        view = SessionView("fixture", "multiple", [choice(1, "保留静态地图。每次两稿，审完再补。")])
        for reverse in (False, True):
            events = [event("decision_fork", 1, target="map"), event("review_capacity", 1, target="Queue"),
                      event("delegation_scope", 1, target="queue"), event("decision_fork", 1, target="QUEUE")]
            ep, = _attach_episode_metadata(view, [arc("S2", 1, 1, *events[::(-1 if reverse else 1)])])
            self.assertTrue(valid_l2_episodes(view, [ep]))
            self.assertCountEqual([c["check_id"] for c in ep["candidate_checks"]], ["D4-C1", "D4-C2"])
            self.assertCountEqual([e["event_type"] for e in ep["events"]], ["decision_fork", "review_capacity"])
            item, = _l3_items(view, ep, ep["candidate_checks"], "one")
            self.assertEqual(len(item["candidates"]), 2)
            plan = plan_decision_sample([(view, {"episodes": [ep]})], max_decisions=1)
            self.assertEqual(len(plan.selected_ids), 1)
            self.assertEqual(plan.metadata["question_coverage"]["D4-C2"]["selected"], 1)

    def test_one_verification_policy_separate_from_later_release(self):
        view = SessionView("fixture", "check", [
            choice(1, "逐行对照价目表，错误则退回。", assistant_text="核验后发现漏项"),
            choice(2, "我知道价格没对上，仍发出去。", assistant_text="发布后的信息"),
        ])
        ep, = _attach_episode_metadata(view, [arc("S2", 1, 2,
            event("verification_design", 1), event("verification_design", 1),
            event("delivery_or_release_gate", 1, 2), event("verification_design", 2))])
        early, late = _l3_items(view, ep, ep["candidate_checks"], "report")
        self.assertEqual([c["check_id"] for c in early["candidates"]], ["D3-C1"])
        self.assertNotIn("核验后发现漏项", early["prompt"])
        self.assertNotIn("仍发出去", early["prompt"])
        self.assertIn("核验后发现漏项", late["prompt"])
        self.assertNotIn("发布后的信息", late["prompt"])
        self.assertEqual([c["check_id"] for c in late["candidates"]], ["D3-C1", "D3-C3"])

    def test_changed_policy_not_merged_or_retroactively_upgraded(self):
        view = SessionView("fixture", "policy", [
            choice(1, "以后按本表做。"), choice(2, "试过以后发现有冲突，删掉第二列。"),
        ])
        for kind in ("verification_design", "method_design", "delegation_scope", "review_capacity"):
            ep, = _attach_episode_metadata(view, [arc("S2", 1, 2, event(kind, 1), event(kind, 1, 2))])
            self.assertEqual(len(ep["candidate_checks"]), 2)
            first, second = list(_decision_inputs(view, ep, ep["candidate_checks"]))
            self.assertNotIn("删掉第二列", first[2])
            self.assertIn("删掉第二列", second[2])
            cand, = second[1]
            row = {k: cand[k] for k in ("check_id", "candidate_id", "event_type", "target")}
            row.update(verdict="STRONG", actor_attribution="human_authored", evidence_turns=[1], reason="旧决定")
            self.assertTrue(validate_l3_output({"checks": [row]}, [cand], {1, 2}))
            row.update(evidence_turns=[2])
            self.assertFalse(validate_l3_output({"checks": [row]}, [cand], {1, 2}))

    def test_method_design_dominates_plain_invocation_only_for_the_same_object(self):
        view = SessionView("fixture", "method", [choice(1, "改造旧模板，并用分组表。")])
        ep, = _attach_episode_metadata(view, [arc("S2", 1, 1, event("method_reuse_opportunity", 1),
            event("method_design", 1), event("method_reuse_opportunity", 1, target="group"))])
        self.assertEqual([c["event_type"] for c in ep["candidate_checks"]], ["method_design", "method_reuse_opportunity"])

    def test_upstream_generated_work_does_not_become_delegation(self):
        view = SessionView("fixture", "upstream", [choice(1, "讨论需求"), choice(2, "照以下流程检查",
                            possible_text_sources=[{"kind": "prior_agent_message"}])])
        for kind in ("verification_design", "method_design", "delegation_scope", "review_capacity",
                     "decision_fork", "method_reuse_opportunity"):
            ep, = _attach_episode_metadata(view, [arc("S2", 1, 2, event(kind, 1, 2))])
            self.assertFalse(ep["events"])
            self.assertFalse(ep["candidate_checks"])

    def test_a_routing_or_method_proposal_cannot_borrow_an_earlier_human_choice(self):
        view = SessionView("fixture", "prior", [choice(1, "列几个建议。"), choice(2, "选 B。")])
        for kind in ("decision_fork", "method_reuse_opportunity"):
            ep, = _attach_episode_metadata(view, [arc("S2", 1, 2, event(kind, 1, 2))])
            c, = ep["candidate_checks"]
            row = {k: c[k] for k in ("check_id", "candidate_id", "event_type", "target")}
            row.update(verdict="BASIC", actor_attribution="human_selected_ai_proposal", evidence_turns=[1],
                       reason="选择方案")
            error, = validate_l3_output({"checks": [row]}, [c], {1, 2})
            self.assertIn("第 2 轮 HUMAN", error)
            self.assertNotIn("选 B", error)
            row["evidence_turns"] = [2]
            self.assertFalse(validate_l3_output({"checks": [row]}, [c], {1, 2}))


class PriorBrief(unittest.TestCase):
    def test_restore_interview_constraints_without_machine_output_or_other_branch(self):
        turns = [choice(i, f"step-{i}", assistant_text=f"response-{i}") for i in range(1, 10)]
        turns[0].context_before_messages = [{"text": "old machine summary"}]
        turns[1].user_text = "旧合同的名称必须匿名"
        turns[2].user_text = "unselected-sibling"
        turns[6].as_of_submission = True
        turns[6].prior_evidence = tuple(PriorEvidence(f"turn-{i}", i, "", "") for i in (1, 2, 4, 5, 6))
        view = SessionView("fixture", "interview", turns)
        episodes = _attach_episode_metadata(view, [arc("S1", 1, 6), arc("S2", 7, 8, event("constrained_change", 7)),
                                                   arc("S4", 9, 9, event("delivery_or_release_gate", 9))])
        self.assertTrue(valid_l2_episodes(view, episodes))
        ep = episodes[1]
        _, prompt, turns_seen = _prepare_decision_input(view, ep, ep["candidate_checks"])
        self.assertIn("旧合同的名称必须匿名", prompt)
        self.assertIn(2, turns_seen)
        for value in ("unselected-sibling", "step-8", "response-2", "old machine summary"):
            self.assertNotIn(value, prompt)
        self.assertNotIn(3, turns_seen)
        self.assertEqual(prompt, _l3_items(view, ep, ep["candidate_checks"], "item")[0]["prompt"])
        final = episodes[-1]
        self.assertIn("旧合同的名称必须匿名", _prepare_decision_input(view, final, final["candidate_checks"])[1])

    def test_extra_history_preserves_complete_small_inputs_and_reports_omissions(self):
        texts = ["不得公开", "一" * 7000, "后记", "4", "5", "6", "执行"]
        view = SessionView("fiction", "long", [choice(i, t) for i, t in enumerate(texts, 1)])
        _, ep = _attach_episode_metadata(view, [arc("S1", 1, 6), arc("S2", 7, 7, event("framing_request", 7))])
        _, prompt, visible = _prepare_decision_input(view, ep, ep["candidate_checks"])
        self.assertIn("不得公开", prompt)
        self.assertIn("后记", prompt)
        self.assertIn("补充预算", prompt)
        self.assertNotIn("一" * 100, prompt)
        self.assertNotIn(2, visible)
        ep["context_pointers"]["prior_brief_span"] = [1, 7]
        with self.assertRaises(ValueError):
            _prepare_decision_input(view, ep, ep["candidate_checks"])

    def test_backend_run_compaction_preserves_every_command_and_visibility_boundary(self):
        steps = [dict(ordinal=i, tool="runner", outcome="success", summary=f"operation-{i}",
                      receipt_visibility="backend_returned_only") for i in range(1, 8)]
        steps[2].update(outcome="error", diagnostic="details")
        steps[4].update(test_invocation=True, test_result="passed")
        steps[6].update(write_paths=["file.md"], receipt_visibility="ui_confirmed")
        rendered = render_turn_block(choice(1, "please check", step_stats={"total": 7}, steps_summary=steps))
        for i in range(1, 8):
            self.assertEqual(rendered.count(f"operation-{i}"), 1)
        self.assertEqual(rendered.count("STEP: outcome=success receipt_visibility=backend_returned_only"), 3)
        for fact in ("diagnostic=details", "TEST[ok]", "receipt_visibility=ui_confirmed", "WRITES: file.md"):
            self.assertIn(fact, rendered)


class NativeAttribution(unittest.TestCase):
    envelope = ("<USER_REQUEST> @[Quote] 同意第三项 </USER_REQUEST>\n"
                "<ADDITIONAL_METADATA>\nThe current local time is: 2026-08-17T13:00:00.\n"
                "The user has mentioned some items in the form ...\n"
                "@[Quote] is a [Text Block]: 价格逐条核对，差异则暂停。\n"
                "@[Quote] is a [Text Block]: 不公开旧合同。\n</ADDITIONAL_METADATA>")

    def test_native_and_legacy_snapshot_keep_voice_and_reference_separate(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            native = root / "antigravity" / "brain" / "trial" / ".system_generated" / "logs" / "transcript.jsonl"
            native.parent.mkdir(parents=True)
            raw = {"step_index": 1, "type": "USER_INPUT", "source": "USER_EXPLICIT",
                   "created_at": "2026-08-17T13:00:00Z", "content": self.envelope}
            native.write_text(json.dumps(raw))
            new, = read_discovered(native, {})
            turn, = new["turns"]
            self.assertEqual(turn["user_text"], "@[Quote] 同意第三项")
            self.assertEqual(len(turn["answer_parts"]), 2)
            old = copy.deepcopy(new)
            old["turns"][0].pop("answer_parts")
            old["turns"][0]["user_text"] = self.envelope
            path = root / "canonical_sessions.jsonl"
            original = json.dumps(old) + "\n"
            path.write_text(original)
            sessions, _, _ = load_snapshot_sessions(root)
            self.assertEqual(path.read_text(), original)
            self.assertEqual(sessions[0]["turns"][0]["user_text"], turn["user_text"])
            view = build_session_view(sessions, sessions[0])
            prompt = _render_window_prompt(view, view.turns)
            self.assertNotIn("ADDITIONAL_METADATA", prompt)
            self.assertIn("QUOTED_REFERENCE_NOT_AUTHORED", prompt)
            self.assertIn("不公开旧合同", prompt)
            self.assertNotIn("不公开旧合同", prompt.split("HUMAN:\n")[-1])
            old["client"] = "other"
            path.write_text(json.dumps(old))
            self.assertEqual(load_snapshot_sessions(root)[0][0]["turns"][0]["user_text"], self.envelope)

    def test_unverified_pasted_or_broken_envelopes_are_not_silently_erased(self):
        for text in ("分析这个例子\n" + self.envelope, self.envelope[:-8], self.envelope + "额外的人类正文"):
            self.assertEqual(split_desktop_input(text), (text, []))
        settings = "\n<USER_SETTINGS_CHANGE>non-authored settings</USER_SETTINGS_CHANGE>"
        self.assertEqual(split_desktop_input(self.envelope + settings), split_desktop_input(self.envelope))


class ActionEvidenceTests(unittest.TestCase):
    def test_workload_and_authority_are_one_arrangement_at_same_decision(self):
        view = SessionView("fiction", "workload", [
            choice(1, "我一次只能审两件。"),
            choice(2, "每次给两份，我复核后再做其余的。"),
        ])
        raw = arc("S2", 1, 2, event("delegation_scope", 2, target="who decides"),
                  {**event("review_capacity", 1, 2, target="一次只能审两件"), "evidence_note": "复核后再做"})
        ep, = _attach_episode_metadata(view, [raw])
        self.assertTrue(valid_l2_episodes(view, [ep]))
        c, = ep["candidate_checks"]
        self.assertEqual(c["event_type"], "review_capacity")
        self.assertEqual(c["capacity_source_turns"], [1, 2])
        wire, prompt, _ = _prepare_decision_input(view, ep, [c])
        self.assertNotIn("capacity_source_turns", wire[0])
        self.assertNotIn("capacity_source_turns", prompt)
        # An exact statement of capacity in another interpretation is not a human decision on this branch.
        view.turns[-1].as_of_submission = True
        self.assertNotIn("capacity_source_turns", build_candidate_checks(view, ep)[0])
        self.assertFalse(valid_l2_episodes(view, [ep]))

    def test_only_independent_human_sources_certify_a_review_limit(self):
        from semantic.candidates import capacity_sources
        view = SessionView("fiction", "review", [
            choice(1, "必要核验待处理。", assistant_text="我一次只能审两稿。"),
            choice(2, "先传两份。", answer_parts=[{"quoted_text": "我一次只能审两稿。"}]),
            choice(3, "我一次只能审两稿。先传两份。"),
        ])
        for idx in (1, 2, 3):
            ev = dict(event("review_capacity", 1, idx, target="我一次只能审两稿"), evidence_note="先传两份")
            self.assertEqual(capacity_sources(view, ev), (3, 3) if idx == 3 else None)
        for override in (dict(target="先传两份"), dict(evidence_note="先传"), dict(evidence_note="改写"),
                         dict(target="[REDACTED:token]")):
            ev = dict(event("review_capacity", 3, target="先传两份"), evidence_note="先传两份")
            self.assertIsNone(capacity_sources(view, {**ev, **override}))

    def test_investigating_one_hypothesis_cannot_inflate_pre_delivery_verification(self):
        view = SessionView("fiction", "query", [choice(1, "比较两个门店的数据。"), choice(2, "这个推断请再验证一下。")])
        events = [event("unverified_claim_or_tradeoff", 1, 2), event("verification_design", 2, target="check")]
        inquiry, = _attach_episode_metadata(view, [arc("S1", 1, 2, *events)])
        self.assertEqual([row["check_id"] for row in inquiry["candidate_checks"]], ["D2-C1"])
        # Production can have a distinct new inspection rule at the same cutoff.
        commission, = _attach_episode_metadata(view, [arc("S2", 1, 2, *events)])
        self.assertEqual([row["check_id"] for row in commission["candidate_checks"]], ["D2-C1", "D3-C1"])

    def test_routing_preview_does_not_shorten_decision_or_hide_special_receipts(self):
        from semantic.context_builder import ROUTINE_PREVIEW_CHARS
        def command(label):
            return "python3 -c '" + "x" * 160 + label + "y" * 160 + "'"
        steps = [{"tool_name": "exec_command", "outcome": "success", "command": command("routine")},
                 {"tool_name": "exec_command", "outcome": "error", "command": command("diagnostic")},
                 {"tool_name": "exec_command", "outcome": "success", "command": command("written"),
                  "write_paths": ["notes.md"]},
                 {"tool_name": "exec_command", "outcome": "success",
                  "command": "python3 -m pytest " + "a" * ROUTINE_PREVIEW_CHARS + "test_marker" + "b" * 160}]
        for step in steps:
            step.update(timestamp="2026-05-01T10:01:00Z", ended_at="2026-05-01T10:02:00Z")
        human = "ab" * 300 + "完整指令" + "cd" * 400
        session = {"client": "sample", "session_id": "evidence", "turns": [
            {"event_id": "a", "timestamp": "2026-05-01T10:00:00Z", "user_text": human, "steps": steps},
            {"event_id": "b", "timestamp": "2026-05-01T10:03:00Z", "user_text": "核对清单后再决定。", "steps": []}]}
        view = build_session_view([session], session)
        routed = _render_window_prompt(view, view.turns)
        ep, = _attach_episode_metadata(view, [arc("S4", 1, 2, event("delivery_or_release_gate", 2))])
        _, judged, _ = _prepare_decision_input(view, ep, ep["candidate_checks"])
        self.assertNotIn(command("routine"), routed)
        self.assertIn(command("routine"), judged)
        for text in (routed, judged):
            for evidence in (human, "diagnostic", "written", "test_marker", "backend_returned_only"):
                self.assertIn(evidence, text)
        self.assertIn("truncated", routed)
