"""Complete host workflow using the public CLI and only paged fictional evidence."""
import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts import subagent_bridge as cli
from semantic.research_contract import validate_research_submission
from tests.test_l4_subagent_and_submission import (
    _l2_reply, _l3_reply, _make_canonical_session, _make_turn, _write_snapshot,
)


class HostWorkflowTests(unittest.TestCase):
    def invoke(self, command, *args):
        stream = io.StringIO()
        with contextlib.redirect_stdout(stream):
            code = cli.main([command, "--output", str(self.out), *args])
        self.assertEqual(code, 0, stream.getvalue())
        return json.loads(stream.getvalue())

    def return_packet(self, stage):
        """Only use files and short IDs available to a read/write-only worker."""
        batch = self.invoke("resume", "--stage", stage, "--limit", "1")
        task, = batch["shards"]
        self.assertEqual(self.invoke("resume")["shards"], [])
        self.assertEqual(self.invoke("status")["counts"]["in_flight"], 1)
        pages = [Path(path).read_bytes() for path in task["read_paths"]]
        self.assertTrue(all(len(page) < 50000 for page in pages))
        text = b"".join(pages).decode("utf-8")
        packet, _ = json.JSONDecoder().raw_decode(text[text.index('{\n  "shard_id"'):])
        item, = packet["items"]
        self.assertEqual(item["item_id"], "I1")
        prompt = "".join(item["prompt_parts"])
        receipt = json.loads(pages[-1].decode("utf-8").splitlines()[-1].split(" = ", 1)[1])
        self.assertEqual(receipt, task["receipt_id"])
        if stage == "l2":
            self.assertGreater(len(pages), 1)
            self.assertIn("fictional-tail", prompt)
            reply = _l2_reply(item)
            reply["episodes"][0]["events"].append(dict(
                event_type="delegation_scope", turn_indices=[1], target="banner", evidence_note="fictional-tail"))
        elif stage == "action_review":
            reply = {"items": [{"id": row["id"], "remove": []} for row in json.loads(prompt)]}
        else:
            reply = _l3_reply(item)
        data = {"receipt_id": receipt, "results": {item["item_id"]: reply}}
        Path(task["output_path"]).write_text(json.dumps(data), encoding="utf-8")
        self.assertEqual(self.invoke("status")["counts"]["returned"], 1)
        self.assertEqual(self.invoke("resume")["shards"], [])
        return task

    @patch("semantic.subagent_bridge.detect_available_harnesses", return_value=[])
    def test_cli_preflight_to_completed_report_with_paged_receipts(self, _):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, HOME=tmp, USERPROFILE=tmp):
            self.out = Path(tmp) / "evaluation"
            snap = Path(tmp) / "snapshot"
            text = "虚构内容" * 5000 + "fictional-tail"
            _write_snapshot(snap, [_make_canonical_session("mock", "one", [_make_turn(1, text)])])
            common = ["--snapshot", str(snap), "--judge-model", "mock"]
            quote = self.invoke("preflight", *common, "--backend", "host_subagent")["budget"]
            self.invoke("confirm-budget", "--quote-id", quote["quote_id"], "--mode", "standard")
            options = [*common, "--summary-only"]
            export = self.invoke("export-l2", *options)
            self.assertNotIn("shards", export)
            self.assertEqual(export["shard_count"], 1)
            first = self.return_packet("l2")
            sample = self.invoke("calibrate-host", "--quote-id", quote["quote_id"], "--run-id", export["run_id"],
                                 "--sample-shards", "1", "--sample-tokens", "30000")
            self.assertEqual(sample["observed_tokens"], 30000)
            review = self.invoke("import-l2-export-l3", *options)
            self.assertEqual(review["status"], "needs_action_review")
            self.assertNotIn("shards", review)
            self.return_packet("action_review")
            scoring = self.invoke("import-l2-export-l3", *options)
            self.assertEqual(scoring["status"], "ready_for_l3")
            self.assertNotIn("shards", scoring)
            self.assertEqual(scoring["budget_update"]["sample_tokens"], 30000)
            self.return_packet("l3")
            result = self.invoke("import-l3-score", *options, "--no-install-id")
            self.assertEqual(result["status"], "completed")
            self.assertEqual(self.invoke("status")["next"], "done")
            self.assertEqual(self.invoke("resume")["shards"], [])
            payload = (self.out / "anonymous_submission.json").read_text(encoding="utf-8")
            validate_research_submission(json.loads(payload))
            for marker in ("fictional-tail", "receipt_id", "read_paths", "prompt_parts", "claim_id",
                           "binding", "host_sample", "sample_tokens", first["claim_id"], first["receipt_id"], str(snap)):
                self.assertNotIn(marker, payload)
