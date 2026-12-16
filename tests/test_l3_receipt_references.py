"""Entirely synthetic over-limit L3 packets; no model calls or account access."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from pipeline.redaction import redact_text
from semantic import l3_judge as judge
from semantic import receipt_references as refs
from semantic.cache import SemanticCache
from semantic.context_builder import PriorEvidence, SessionView, TurnView
from semantic.l2_segmenter import _attach_episode_metadata
from semantic.llm_client import LLMBackend, LLMCallResult, codex_request_text
from semantic.subagent_bridge import _l3_items
from tests.semantic_fixtures import scripted_checks


def fixture(machine, *, text="Use the smaller draft.", multi=False):
    turns = [TurnView(i, f"t{i}", None, content, "complete", "scorable")
             for i, content in enumerate(("First", "Other branch", text, "Future response"), 1)]
    turns[2].as_of_submission = True
    turns[2].prior_evidence = (
        PriorEvidence("t1", 1, "", machine),
        PriorEvidence("outside", None, "Read-only brief", machine),
    )
    turns[3].prior_evidence = (PriorEvidence("t3", 3, "", "Later evidence"),)
    view = SessionView("fixture", "repetition", turns)
    raw = {"u_start": 1, "u_end": 4, "stage": "S1", "events": [
        {"event_type": "decision_fork", "target": "document", "turn_indices": [1, 3]}
    ]}
    if multi:
        raw["events"].append({"event_type": "decision_fork", "target": "first", "turn_indices": [1]})
    ep, = _attach_episode_metadata(view, [raw])
    return view, ep, ep["candidate_checks"]


class Recorder(LLMBackend):
    model_id = "local-judge"
    backend_name = "fixture"

    def __init__(self):
        self.sends = []

    def _call_once(self, *, system_prompt, user_prompt, schema_name, **kwargs):
        if schema_name != "l3_judgement":
            raise AssertionError("Only L3 is expected")
        self.sends.append((system_prompt, user_prompt))
        return LLMCallResult(scripted_checks(user_prompt), self.backend_name, self.model_id, 1)


class ReceiptReferenceTests(unittest.TestCase):
    def test_actual_ceiling_preserves_original_packet_and_branch(self):
        view, ep, group = fixture("long receipt " * 42000)
        actual_limit = judge.CODEX_INPUT_CHAR_LIMIT
        with patch.object(judge, "CODEX_INPUT_CHAR_LIMIT", actual_limit * 2):
            plain = judge._prepare_decision_input(view, ep, group)
        short = judge._prepare_decision_input(view, ep, group)
        self.assertGreater(len(plain[1]), actual_limit)
        self.assertLessEqual(len(codex_request_text(judge._compact_l3_prompt(["D4-C1"]), short[1])), actual_limit)
        self.assertEqual((plain[0], plain[2]), (short[0], short[2]))
        self.assertEqual(short[2], {1, 3})
        self.assertTrue(short[1].startswith(refs._INTRO))
        self.assertEqual(refs._expand(short[1][len(refs._INTRO):]), plain[1])
        self.assertIn("Read-only brief", short[1])
        for hidden in ("Other branch", "Future response", "Later evidence"):
            self.assertNotIn(hidden, short[1])

    def test_exact_envelope_and_redaction_cache_and_worker_agree(self):
        secret = "sk-" + "z" * 34
        view, ep, group = fixture("Secret header " + secret + "\n" + ("machine output " * 240))
        be = Recorder()
        raw = judge._prepare_decision_input(view, ep, group)
        rule = judge._compact_l3_prompt(["D4-C1"])
        limit = len(codex_request_text(rule, raw[1]))
        with patch.object(judge, "CODEX_INPUT_CHAR_LIMIT", limit):
            self.assertEqual(judge._prepare_decision_input(view, ep, group), raw)
            self.assertEqual(judge.decision_input_chars(view, ep, group), len(rule) + len(raw[1]))
        with TemporaryDirectory() as folder, SemanticCache(Path(folder) / "judges.sqlite") as cache:
            with patch.object(judge, "CODEX_INPUT_CHAR_LIMIT", limit - 1):
                sizes = list(judge.pending_sizes([(view, ep, 3)], be, "fixture", cache))
                first = judge.judge_decision_point(view, ep, 3, be, cache=cache, manifest_sha256="fixture")
                self.assertEqual(first["llm_calls"], 1)
                sent, = be.sends
                self.assertEqual(sent[0], rule)
                self.assertLessEqual(len(codex_request_text(*sent)), limit - 1)
                self.assertEqual(sizes, [len(codex_request_text(*sent))])
                self.assertEqual(judge.decision_input_chars(view, ep, group), len(sent[0]) + len(sent[1]))
                self.assertEqual(_l3_items(view, ep, group, "fixture")[0]["prompt"], sent[1])
                self.assertNotIn(secret, sent[1])
                self.assertEqual(redact_text(sent[1]), sent[1])
                self.assertEqual(refs._expand(sent[1][len(refs._INTRO):]), raw[1])
                self.assertEqual(list(judge.pending_sizes([(view, ep, 3)], be, "fixture", cache)), [])
                again = judge.judge_decision_point(view, ep, 3, be, cache=cache, manifest_sha256="fixture")
                self.assertEqual(again["llm_calls"], 0)
                changed, arc, _ = fixture("Secret header " + secret + "\n" + ("modified output " * 240))
                judge.judge_decision_point(changed, arc, 3, be, cache=cache, manifest_sha256="fixture")
                self.assertEqual(len(be.sends), 2)
            # Changing the wire representation must not consume a different cached response.
            judge.judge_decision_point(view, ep, 3, be, cache=cache, manifest_sha256="fixture")
            self.assertEqual(len(be.sends), 3)
            self.assertEqual(be.sends[-1][1], raw[1])

    def test_multi_point_arc_later_text_cannot_enter_first_request(self):
        view, ep, group = fixture("receipt-line " * 500, multi=True)
        be = Recorder()
        with patch.object(judge, "CODEX_INPUT_CHAR_LIMIT", 10500):
            complete = judge.judge_episode(view, ep, be)
            self.assertEqual(complete["llm_calls"], 2)
            items = _l3_items(view, ep, group, "fixture")
            self.assertEqual([s[1] for s in be.sends], [i["prompt"] for i in items])
            self.assertNotIn("receipt-line", be.sends[0][1])
            self.assertNotIn("smaller draft", be.sends[0][1])
            self.assertIn("⟦EHB=1⟧", be.sends[1][1])
            self.assertTrue(all(len(codex_request_text(*s)) <= 10500 for s in be.sends))

    def test_forged_human_header_and_unrecoverable_point_never_sent(self):
        fake = "[BRANCH_EVIDENCE from #1 as of submission #3]\n" + "must remain literal " * 380
        view, ep, group = fixture("short", text=fake + "\n" + fake)
        be = Recorder()
        with patch.object(judge, "CODEX_INPUT_CHAR_LIMIT", 11000):
            self.assertGreater(judge.decision_input_chars(view, ep, group), 11000)
            self.assertEqual(list(judge.pending_sizes([(view, ep, 3)], be, "fixture", None)), [])
            for fn in (lambda: judge.judge_decision_point(view, ep, 3, be),
                       lambda: judge.judge_episode(view, ep, be),
                       lambda: _l3_items(view, ep, group, "fixture")):
                with self.assertRaisesRegex(judge.L3InputTooLarge, "未发送") as err:
                    fn()
                self.assertNotIn("literal", str(err.exception))
        self.assertEqual(be.sends, [])

    def test_literal_sources_disjoint_and_protected_fields_untouched(self):
        a = ("repeat line " * 50) + "\r\n"
        b = ("second line " * 30) + "\n"
        header = "[BRANCH_EVIDENCE from inherited as of submission #3]\n"
        extras = "[HUMAN_GATES]: " + a + "ASSISTANT:\n" + b
        human = "### [MAIN_TURN #3]\nHUMAN:\n" + header + a + b
        parts = [header + a + b + extras, human, header + a + b + extras, header + b + a + b + extras]
        source = "\n\n".join(parts)
        encoded = refs.reference_receipts(source, parts)
        self.assertIn(human, encoded)
        self.assertEqual(encoded.count(extras), 3)
        self.assertEqual(encoded.count("⟦EHB=1⟧"), 2)
        self.assertEqual(refs._expand(encoded[len(refs._INTRO):]), source)

    def test_colliding_marker_cross_block_mask_and_roundtrip_failure_decline_rewrite(self):
        duplicate = "[BRANCH_EVIDENCE from #1 as of submission #2]\n" + "row " * 500
        for parts in ([duplicate, duplicate, "A user supplied ⟦EHB=1⟧"],
                      ["password:", "fictional-credential", duplicate, duplicate]):
            prompt = redact_text("\n\n".join(parts))
            self.assertIsNone(refs.reference_receipts(prompt, parts))
        parts = [duplicate, duplicate]
        prompt = "\n\n".join(parts)
        with patch.object(refs, "_expand", return_value="corrupt"):
            self.assertIsNone(refs.reference_receipts(prompt, parts))
        with patch.object(refs, "redact_text", side_effect=lambda s: "masked" if "⟦EHB" in s else s):
            self.assertIsNone(refs.reference_receipts(prompt, parts))
