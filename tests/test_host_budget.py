"""Host usage previews and measured L2 samples. Fictional data and no live host."""
import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts import subagent_bridge as gui
from semantic import budget, run_usage
from tests.semantic_fixtures import bind_local_snapshot
from tests.test_report_cases import _answer_shards
from tests.test_resample_census import Fiction, fixture


class HostBudgetTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.out = Path(tmp.name) / "evaluation"
        self.snap = Path(tmp.name) / "snap"
        fixture(self.snap, 8)
        bind_local_snapshot(self.snap)
        self.backend = Fiction()
        self.common = ["--output", str(self.out), "--snapshot", str(self.snap), "--judge-model", self.backend.model_id]
        detect = patch("semantic.subagent_bridge.detect_available_harnesses", return_value=[])
        detect.start()
        self.addCleanup(detect.stop)

    def command(self, *args):
        stream = io.StringIO()
        with contextlib.redirect_stdout(stream):
            code = gui.main(list(args))
        return code, json.loads(stream.getvalue())

    def preview(self, *extra):
        code, data = self.command("preflight", *self.common, "--backend", "host_subagent", *extra)
        self.assertEqual(code, 0)
        return data["budget"]

    def begin(self, *extra):
        q = self.preview(*extra)
        self.quote_id = q["quote_id"]
        budget.confirm(self.out, self.quote_id, "standard")
        code, _ = self.command("export-l2", *self.common)
        self.assertEqual(code, 0)
        self.l2 = json.loads((self.out / "l2_manifest.json").read_bytes())
        self.run_id = self.l2["binding"]["run_id"]
        return q["options"]["standard"]

    def sample(self, shards, tokens, *, seconds=None):
        return self.command("calibrate-host", "--output", str(self.out), "--quote-id", self.quote_id,
                            "--run-id", self.run_id, "--sample-shards", str(shards), "--sample-tokens", str(tokens),
                            *(["--elapsed-seconds", str(seconds)] if seconds is not None else []))

    def test_host_billing_unknown_and_overhead_is_not_an_http_switch(self):
        ref = self.preview()
        self.assertEqual(ref["billing"], "unknown")
        self.assertIn("子会话", ref["message_zh"])
        self.assertIn("API", ref["message_zh"])
        self.assertNotIn("订阅扣额", ref["message_zh"])
        q = self.preview("--host-billing", "api", "--host-overhead-tokens", "82000")
        self.assertEqual((q["backend"], q["billing"], q["host_overhead_tokens"]), ("host_subagent", "api", 82000))
        self.assertIn("按 API 用量计费", q["message_zh"])
        for mode, plan in q["options"].items():
            self.assertIsNone(plan["api_price"])
            self.assertGreater(plan["tokens"]["reference"], ref["options"][mode]["tokens"]["reference"])
            self.assertGreater(plan["components"]["l2"], 82000 * plan["l2_requests"])
            self.assertGreater(plan["components"]["l3"], 82000 * plan["l3_expected_requests"])
        with self.assertRaises(ValueError):
            self.preview("--host-overhead-tokens", "-1")
        with self.assertRaises(ValueError):
            self.command("preflight", *self.common, "--backend", "codex_cli", "--host-billing", "api")
        budget.confirm(self.out, q["quote_id"], "standard")
        with self.assertRaises(ValueError):
            self.preview("--host-billing", "subscription")
        self.assertGreater(run_usage.estimate_remaining(budget.read(self.out), 1, 25), 82000)

    def test_calibration_rejects_missing_stale_and_invalid_samples(self):
        self.begin()
        for n, tokens, seconds in [(0, 100, 1), (1, -4, 1), (100, 100, 1), (1, 1, "inf"), (1, 1, "nan")]:
            with self.subTest(n=n, tokens=tokens, seconds=seconds), self.assertRaises(ValueError):
                self.sample(n, tokens, seconds=seconds)
        with self.assertRaises(ValueError):
            self.sample(1, 100)
        _answer_shards({"shards": self.l2["shards"][:1]}, self.backend, "l2_segmentation")
        with self.assertRaises(ValueError):
            self.sample(2, 100)
        with self.assertRaises(ValueError):
            run_usage.calibrate_host(self.out, "old", 1, 100)
        with self.assertRaises(ValueError):
            run_usage.calibrate_host(self.out, self.quote_id, 1, 100, run_id="old")
        path = Path(self.l2["shards"][0]["output_path"])
        packet = json.loads(path.read_bytes())
        packet["binding"]["input_sha256"] = "bad"
        path.write_text(json.dumps(packet), encoding="utf-8")
        with self.assertRaises(ValueError):
            self.sample(1, 100)
        self.assertNotIn("host_sample", budget.read(self.out))

    def test_first_batch_replaces_only_its_own_estimate(self):
        plan = self.begin("--host-billing", "subscription", "--host-overhead-tokens", "81000")
        _answer_shards({"shards": self.l2["shards"][:2]}, self.backend, "l2_segmentation")
        code, update = self.sample(2, 140000, seconds=93)
        self.assertEqual(code, 0)
        self.assertEqual(update["tokens_per_shard"], 70000)
        self.assertEqual(update["observed_scope"], "l2_sample")
        self.assertEqual(update["observed_tokens"], 140000)
        self.assertEqual(update["remaining_tokens_estimate"] + 140000, update["projected_tokens"])
        self.assertGreater(update["remaining_minutes_estimate"], 0)
        self.assertLessEqual(update["projected_tokens"], plan["tokens"]["reference"] + len(self.l2["shards"]))
        self.assertTrue(self.sample(2, 140000, seconds=93)[1]["already_applied"])
        with self.assertRaises(ValueError):
            self.sample(2, 160000, seconds=93)

    def test_released_sample_cannot_be_accepted_when_an_old_worker_replies_late(self):
        self.begin()
        code, assigned = self.command("resume", "--output", str(self.out), "--limit", "1")
        self.assertEqual(code, 0)
        self.command("release", "--output", str(self.out), "--claim-id", assigned["shards"][0]["claim_id"])
        _answer_shards({"shards": self.l2["shards"][:1]}, self.backend, "l2_segmentation")
        with self.assertRaises(ValueError):
            self.sample(1, 1000)
        self.assertNotIn("host_sample", budget.read(self.out))

    def test_calibrated_directory_must_resume_the_same_run(self):
        self.begin()
        _answer_shards({"shards": self.l2["shards"][:1]}, self.backend, "l2_segmentation")
        self.assertEqual(self.sample(1, 30000)[0], 0)
        with self.assertRaisesRegex(ValueError, "resume"):
            self.command("export-l2", *self.common)
        self.assertEqual(self.command("status", "--output", str(self.out))[1]["run_id"], self.run_id)
        state = budget.read(self.out)
        state["host_sample"]["run_id"] = "old"
        budget.save(self.out / budget.FILE, state)
        with self.assertRaisesRegex(ValueError, "L2"):
            self.command("resume", "--output", str(self.out))
        with self.assertRaisesRegex(ValueError, "L2"):
            self.command("import-l2-export-l3", *self.common)

    def test_large_sample_pauses_before_more_dispatch_and_survives_resume(self):
        plan = self.begin()
        _answer_shards({"shards": self.l2["shards"][:1]}, self.backend, "l2_segmentation")
        code, pause = self.sample(1, 248000)
        self.assertEqual((code, pause["status"]), (3, "needs_budget_confirmation"))
        self.assertEqual(pause["previous_high"], plan["tokens"]["high"])
        self.assertEqual(self.sample(1, 248000), (3, pause))
        self.assertEqual(self.command("resume", "--output", str(self.out)), (3, pause))
        self.assertEqual(self.command("import-l2-export-l3", *self.common), (3, pause))
        with self.assertRaises(ValueError):
            budget.confirm(self.out, self.quote_id, "continue")
        budget.confirm(self.out, pause["quote_id"], "continue")
        self.assertTrue(self.sample(1, 248000)[1]["already_applied"])
        _answer_shards({"shards": self.l2["shards"][1:]}, self.backend, "l2_segmentation")
        code, data = self.command("import-l2-export-l3", *self.common)
        if code == 3:  # L3 can expand further when actual candidate counts are known.
            self.assertGreater(data["projected_tokens"], pause["proposed_high"])
            budget.confirm(self.out, data["quote_id"], "continue")
            code, data = self.command("import-l2-export-l3", *self.common)
        self.assertEqual(code, 0)
        update = data["budget_update"]
        self.assertIsNone(update["observed_tokens"])
        self.assertEqual(update["sample_tokens"], 248000)
        self.assertEqual(update["pending_shards"], len(data["shards"]))
        self.assertLess(update["pending_shards"], update["pending_decisions"])
        self.assertEqual(update["remaining_tokens_estimate"], 248000 * update["pending_shards"])
        for secret in ("secret-", "choice-", str(self.snap)):
            self.assertNotIn(secret, (self.out / budget.FILE).read_text(encoding="utf-8"))

    def test_reject_extension_stops_host_work(self):
        self.begin()
        _answer_shards({"shards": self.l2["shards"][:1]}, self.backend, "l2_segmentation")
        code, pause = self.sample(1, 500000)
        self.assertEqual(code, 3)
        budget.confirm(self.out, pause["quote_id"], "stats_only")
        self.assertEqual(budget.public(budget.read(self.out))["status"], "stopped")
        with self.assertRaises(ValueError):
            self.sample(1, 500000)
        with self.assertRaises(ValueError):
            self.command("export-l2", *self.common)
