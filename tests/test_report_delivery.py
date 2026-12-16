"""Fictional local report delivery through the two supported CLI entry points."""
from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts import build_report, run_semantic_eval, subagent_bridge
from scripts.submit_anonymous import _record_consent
from semantic import llm_client
from semantic.model_router import resolve_routed_backends
from semantic.subagent_bridge import export_l2_shards, import_l2_and_export_l3
from tests.test_report_cases import _answer_shards, _snapshot
from tests.test_report_review import TEXT, reply
from tests.test_resample_census import Fiction


class ReportDelivery(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.snapshot = self.root / "snapshot"
        self.out = self.root / "evaluation"
        self.page = self.out / "else-human-bench-report.html"
        self.prompt = self.out / "report_review_prompt.json"
        self.answer = self.out / "report_review_reply.json"
        _record_consent(self.out, "local_only", None)
        _snapshot(self.snapshot)
        self.backend = Fiction()

    def command(self, entry, args):
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(entry(args), 0)
        return output.getvalue()

    def render(self, *options):
        return self.command(build_report.main, [
            "--eval-dir", str(self.out), "--snapshot", str(self.snapshot), "--html-out", str(self.page), *options])

    def originals(self):
        return {name: (self.out / name).read_bytes() for name in (
            "score_report.json", "anonymous_submission.json", "l2_episodes.jsonl", "l3_judgements.jsonl")}

    def check_page(self, applied):
        html = self.page.read_text(encoding="utf-8")
        self.assertIn("个人 AI 协作报告", html)
        if applied:
            self.assertIn('id="moments"', html)
            self.assertEqual(html.count("<blockquote>「choice-"), 3)
            self.assertNotIn('Synthetic response', html)
        for body in TEXT:
            for sentence in body.values():
                self.assertEqual(sentence in html, applied, sentence)
        self.assertNotIn("Private evidence", html)
        self.assertNotIn("Private fixture", html)
        self.assertNotIn("private-error-detail", html)

    def prepare_cli(self):
        from tests.semantic_fixtures import confirm_fixture
        confirm_fixture(self.snapshot, self.out, "--no-batch", "--workers", "1")
        route = resolve_routed_backends(
            backend="codex_cli", model=self.backend.model_id, reasoning_effort="low", skip_canary=True,
            canary_cache_path=None, backend_factory=lambda _: self.backend, env={}, home_dir=self.root)
        with patch.object(run_semantic_eval, "resolve_routed_backends", return_value=route):
            self.command(run_semantic_eval.main, ["--snapshot", str(self.snapshot), "--output", str(self.out),
                                                   "--no-batch", "--workers", "1", "--no-install-id"])

    def test_cli_one_batch_cached_and_timeout_fallback(self):
        self.prepare_cli()
        original = self.originals()
        cases = build_report._compute_breakdowns(self.out, self.snapshot)["cases"]
        self.assertEqual(len(cases), 3)
        for timeout in (False, True):
            with self.subTest(timeout=timeout):
                # Use an independent synthetic evaluation for the one-shot failure case.
                if timeout:
                    self.out = self.root / "other-evaluation"
                    self.page = self.out / "else-human-bench-report.html"
                    _record_consent(self.out, "local_only", None)
                    self.prepare_cli()
                    original = self.originals()
                packets = []

                def dispatch(worker, **params):
                    packet = json.loads(params["user_prompt"])
                    packets.append(packet)
                    if timeout:
                        raise TimeoutError("private-error-detail")
                    return llm_client.LLMCallResult(data=reply(packet), backend="codex_cli",
                                                    model=worker.model_id, latency_ms=1)

                with patch.object(llm_client, "subscription_cli_ready", return_value=True), \
                        patch.object(llm_client, "_find_binary", return_value="fixture-only"), \
                        patch.object(llm_client.CodexCLIBackend, "_dispatch", dispatch):
                    self.render()
                    self.check_page(False)
                    self.assertEqual(packets, [])
                    for _ in range(2):
                        log = self.render("--review-backend", "codex_cli")
                        self.assertIn("review_skipped" if timeout else "review_applied", log)
                        self.assertNotIn("private-error-detail", log)
                        self.check_page(not timeout)
                    packet, = packets
                    self.assertEqual([e["quote"] for e in packet["evidence"]], [e["quote"] for e in cases])
                    self.render()
                    self.check_page(not timeout)
                self.assertEqual(self.originals(), original)

    def test_host_bridge_exports_once_and_imports_only_bound_reply(self):
        from tests.semantic_fixtures import confirm_fixture
        confirm_fixture(self.snapshot, self.out, host=self.backend.model_id)
        l2 = export_l2_shards(self.snapshot, self.out, judge_model=self.backend.model_id)
        _answer_shards(l2, self.backend, "l2_segmentation")
        l3 = import_l2_and_export_l3(self.snapshot, self.out, judge_model=self.backend.model_id)
        _answer_shards(l3, self.backend, "l3_judgement")
        result = json.loads(self.command(subagent_bridge.main, [
            "import-l3-score", "--snapshot", str(self.snapshot), "--output", str(self.out),
            "--judge-model", self.backend.model_id, "--no-install-id", "--build-html", "--export-review"]))
        self.assertNotIn("html_report_error", result)
        self.assertTrue(self.page.samefile(result["html_report_path"]))
        self.assertTrue(self.prompt.samefile(result["review_prompt_path"]))
        self.check_page(False)
        original = self.originals()
        packet = json.loads(self.prompt.read_text(encoding="utf-8"))
        self.assertEqual(len(packet["evidence"]), 3)
        self.assertNotIn("review_prompt_ready", self.render("--export-review"))
        self.assertEqual(json.loads(self.prompt.read_text(encoding="utf-8")), packet)
        body = reply(packet)
        self.answer.write_text(json.dumps(dict(body, binding="wrong")), encoding="utf-8")
        self.assertIn("review_skipped", self.render("--host-review", str(self.answer)))
        self.check_page(False)
        self.answer.write_text(json.dumps(body), encoding="utf-8")
        self.assertIn("review_applied", self.render("--host-review", str(self.answer)))
        self.check_page(True)
        self.render()
        self.check_page(True)
        self.assertEqual(self.originals(), original)
