"""Controlled comparisons on fictional, fully specified decision packets."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from semantic.cache import SemanticCache
from semantic.context_builder import SessionView, _format_compact_steps
from semantic.l2_segmenter import _attach_episode_metadata
from semantic.l3_judge import (
    _prepare_decision_input, focused_packet, judge_decision_point, judge_episode,
)
from semantic.llm_client import LLMBackend, LLMCallResult, MeteredBackend
from tests.semantic_fixtures import scripted_checks
from tests.test_supervision_and_design import choice, event, arc


def case(kind="decision_fork", *, cite_prior=False):
    # Large, unrelated read-only commands, plus independent high-signal facts.
    steps = [dict(tool="exec_command", ordinal=i, outcome="success", receipt_visibility="backend_returned_only",
                  summary="inspect fixture-" + str(i) + " " + ("parameter " * 650) + "middle-" + str(i)
                          + " - " + "line " * 70) for i in range(1, 9)]
    steps += [dict(steps[0], summary="write-subject", ordinal=9, write_paths=["example.md"]),
              dict(steps[0], summary="test-subject", ordinal=10, test_invocation=True, test_result="passed"),
              dict(steps[0], summary="error-subject", ordinal=11, outcome="error", diagnostic="details of error")]
    v = SessionView("fiction", "one", [
        choice(1, "Keep the reporting years aligned.", step_stats={"total":len(steps)}, steps_summary=steps),
        choice(2, "Make three proposals.", assistant_text="A short proposal; B long-form."),
        choice(3, "Do both include last year?", assistant_text="Only the second includes the comparison."),
        choice(4, "Use the long-form approach because it preserves the annual comparison."),
        choice(5, "Future evidence must stay hidden."),
    ])
    ev = event(kind, *([1,4] if cite_prior else [4]))
    ep, = _attach_episode_metadata(v, [arc("S1",1,5,ev)])
    return v, ep


class Judge(LLMBackend):
    model_id = "frozen"
    backend_name = "fixture"

    def __init__(self, preview):
        self.calls = []
        self.preview = preview

    def _call_once(self, *, system_prompt, user_prompt, **kwargs):
        self.calls.append(user_prompt)
        if "空 checks 数组" in system_prompt:
            if self.preview == "abstain":
                data = {"checks": []}
            elif self.preview == "bad":
                data = {"checks":[None]}
            else:
                data = scripted_checks(user_prompt, {"D4-C1": self.preview})
        else:
            data = scripted_checks(user_prompt, {"D4-C1":"STRONG"})
        return LLMCallResult(data, self.backend_name, self.model_id, 2, usage={"total_tokens":55})


class FocusTests(unittest.TestCase):
    def test_ambiguous_dangerous_and_explicit_links_keep_the_full_packet(self):
        for kind in ("decision_fork", "delivery_or_release_gate", "external_fault_report",
                     "delegation_scope", "verification_design", "method_design", "cross_session_handoff"):
            v, ep = case(kind)
            group = ep["candidate_checks"]
            self.assertTrue(group)
            full = _prepare_decision_input(v, ep, group)
            brief = focused_packet(v, ep, 4, group, full)
            if kind == "decision_fork":
                self.assertLess(len(brief), len(full[1])*.6)
                self.assertIn("middle-1", full[1])
                self.assertNotIn("middle-1", brief)
                for term in ["Keep the reporting years aligned", "test-subject", "write-subject", "error-subject",
                             "A short proposal", "Only the second", "Use the long-form"]:
                    self.assertIn(term, brief)
                self.assertNotIn("Future evidence", brief)
                for text in ("按第二个来", "Choose the better option according to the logs and previous estimates."):
                    v.turns[3].user_text = text
                    self.assertIsNone(focused_packet(v,ep,4,group,full))
            else:
                self.assertIsNone(brief,kind)
        v, ep = case(cite_prior=True)
        group = ep["candidate_checks"]
        self.assertIsNone(focused_packet(v,ep,4,group,_prepare_decision_input(v,ep,group)))

    def test_abstain_invalid_and_adverse_return_to_identical_full_evidence(self):
        v, ep = case()
        for use_arc in (False, True):
            def run(meter, cache=None, attempts=3):
                if use_arc:
                    return judge_episode(v, ep, meter, cache=cache, max_retries=attempts)
                return judge_decision_point(v, ep, 4, meter, cache=cache, max_retries=attempts)
            base = Judge("STRONG")
            original = run(MeteredBackend(base))
            for preview in ("abstain","bad","FAIL","STRONG"):
                backend = Judge(preview)
                meter = MeteredBackend(backend, focused_context=True)
                with self.subTest(arc=use_arc,preview=preview), TemporaryDirectory() as tmp, \
                        SemanticCache(Path(tmp)/"cache.sqlite") as cache:
                    expected = 1 if preview=="STRONG" else 2
                    output = run(meter, cache)
                    self.assertEqual(output["checks"],original["checks"])
                    self.assertEqual(output["llm_calls"],expected)
                    self.assertEqual(meter.usage["observed_tokens"]["total_tokens"],55*expected)
                    self.assertNotIn("middle-1",backend.calls[0])
                    if expected==2:
                        self.assertEqual(backend.calls[1],base.calls[0])
                    self.assertEqual(run(meter,cache)["llm_calls"],0)
                    self.assertEqual(run(MeteredBackend(Judge("STRONG")),cache)["llm_calls"],1)
            one = Judge("FAIL")
            run(MeteredBackend(one, focused_context=True), attempts=1)
            self.assertEqual(one.calls,base.calls)

    def test_identical_routine_commands_compact_within_one_receipt_only(self):
        v,_=case()
        step=v.turns[0].steps_summary[0]
        v.turns[0].steps_summary=[step,dict(step,ordinal=2),dict(step,ordinal=3,outcome="error")]
        for routing in (False,True):
            first="\n".join(_format_compact_steps(v.turns[0],for_routing=routing))
            self.assertEqual(first.count("同本回执步骤 #1"),1)
            self.assertEqual(first.count("middle-1"),1 if routing else 2)
            self.assertIn("#2 exec_command",first)
            self.assertIn("outcome=error",first)
        another = choice(2,"Test.",steps_summary=[step],step_stats={"total":1})
        self.assertIn("middle-1","\n".join(_format_compact_steps(another)))

    def test_same_event_is_reinterpreted_when_visibility_or_gate_changes(self):
        from semantic.context_builder import build_session_view, render_decision_history
        stamps = [f"2026-03-15T08:0{i}:00Z" for i in range(6)]
        rows = [dict(event_id=f"evt-{i}",timestamp=stamp,user_text=f"human-{i}",steps=[])
                for i, stamp in enumerate(stamps)]
        rows[0]["steps"] = [{"tool_name":"test","command":"pytest tests/test_example.py",
                             "timestamp":stamps[0],"outcome":"success","ended_at":stamps[2],
                             "result_visible_at":stamps[3]}]
        rows[0]["human_gates"] = [{"requested_at":stamps[0],"resolved_at":stamps[4],"decision":"approved-later"}]
        session = {"client":"synthetic","session_id":"timing","turns":rows}
        v = build_session_view([session],session)
        def packet(n):
            return "\n".join(render_decision_history([("TURN",t) for t in v.turns[:n]],cutoff=v.turns[n-1]))
        self.assertNotIn("ui_confirmed",packet(3))
        self.assertNotIn("approved-later",packet(4))
        self.assertIn("ui_confirmed",packet(4))
        self.assertIn("approved-later",packet(5))
        self.assertIs(v.turns[4].prior_evidence[0],v.turns[5].prior_evidence[0])
        self.assertNotIn("approved-later",packet(3))
