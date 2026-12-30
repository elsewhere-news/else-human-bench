"""Offline interruption and recovery tests using only fictional worker packets."""
import contextlib
from concurrent.futures import ThreadPoolExecutor
import io
import json
from pathlib import Path
import tempfile
import unittest

from scripts import subagent_bridge as cli
from semantic import budget, dispatch, run_usage, subagent_bridge as bridge
from tests.semantic_fixtures import confirm_fixture
from tests.test_l4_subagent_and_submission import (
    _l2_reply, _l3_reply, _make_canonical_session, _make_turn, _receipt, _write_snapshot,
)


class HostDispatchTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.snap, self.out = Path(tmp.name) / "snap", Path(tmp.name) / "eval"

    def export(self, count=1, workers=2, group=1):
        _write_snapshot(self.snap, [_make_canonical_session("mock", str(i), [
            _make_turn(1, "synthetic-private-body")]) for i in range(count)])
        return bridge.export_l2_shards(self.snap, self.out, judge_model="mock",
                                       max_items_per_shard=group, target_workers=workers)

    def answer(self, shard, reply=_l2_reply):
        items = bridge._read_json(shard["input_path"])["items"]
        _receipt(shard, {it["item_id"]: reply(it) for it in items})

    def import_l2(self):
        return bridge.import_l2_and_export_l3(self.snap, self.out, judge_model="mock")

    def cli(self, *cmd, code=0):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(cli.main([*cmd, "--output", str(self.out)]), code)
        return json.loads(out.getvalue())

    def test_parallel_reservations_survive_restarts_and_respect_capacity(self):
        plan = self.export(4)
        before = {p: p.read_bytes() for p in self.out.rglob("*") if p.is_file()}
        self.assertEqual(dispatch.status(self.out)["counts"]["pending"], 4)
        self.assertEqual(before, {p: p.read_bytes() for p in self.out.rglob("*") if p.is_file()})
        with ThreadPoolExecutor(max_workers=4) as pool:
            calls = list(pool.map(lambda _: dispatch.resume(self.out), range(4)))
        tasks = [s for result in calls for s in result["shards"]]
        self.assertEqual(sorted(s["shard_id"] for s in tasks), ["shard_0000", "shard_0001"])
        self.assertEqual(len({s["claim_id"] for s in tasks}), 2)
        self.assertNotIn("synthetic-private-body", json.dumps(calls))
        self.assertNotIn("binding", tasks[0])
        self.assertIn("read_paths", tasks[0])
        self.assertEqual(dispatch.resume(self.out, limit=12)["next"], "wait")
        self.assertEqual(dispatch.status(self.out)["counts"]["in_flight"], 2)
        with self.assertRaisesRegex(ValueError, "in flight"):
            self.import_l2()
        with self.assertRaisesRegex(ValueError, "in flight"):
            bridge.export_l2_shards(self.snap, self.out, judge_model="mock")
        self.answer(plan["shards"][0])
        third, = dispatch.resume(self.out, limit=12)["shards"]
        self.assertEqual(third["shard_id"], "shard_0002")
        self.assertEqual(dispatch.status(self.out)["counts"]["returned"], 1)

    def test_release_invalidates_late_original_and_never_overwrites_an_answer(self):
        shard, = self.export()["shards"]
        first, = dispatch.resume(self.out)["shards"]
        release = dispatch.release(self.out, claim_id=first["claim_id"])
        self.assertEqual(release["retry_shard_ids"], ["retry_0000"])
        with self.assertRaises(ValueError):
            dispatch.release(self.out, claim_id=first["claim_id"])
        self.answer(shard)
        status = dispatch.status(self.out)
        self.assertEqual(status["counts"]["retry_pending"], 1)
        self.assertEqual(status["counts"]["superseded"], 1)
        retry, = dispatch.resume(self.out)["shards"]
        self.assertNotEqual(retry["output_path"], first["output_path"])
        self.assertNotEqual(retry["receipt_id"], first["receipt_id"])
        self.assertEqual(dispatch.resume(self.out)["shards"], [])
        manifest = bridge._read_json(self.out / "l2_manifest.json")
        self.assertFalse(bridge._read_shards(manifest, self.out)[1])
        self.answer(manifest["retry_shards"][0])
        with self.assertRaises(ValueError):
            dispatch.release(self.out, claim_id=retry["claim_id"])
        self.assertEqual(dispatch.status(self.out)["next"], "import-l2-export-l3")
        self.assertEqual(self.import_l2()["status"], "ready_for_l3")

    def test_status_is_structural_and_does_not_rewrite_partial_or_invalid_receipts(self):
        shard, = self.export(3, group=3)["shards"]
        task, = dispatch.resume(self.out)["shards"]
        item = bridge._read_json(shard["input_path"])["items"][0]
        path = Path(task["output_path"])
        for kind, value in [
            ("invalid", {"receipt_id": "wrong", "results": {}}),
            ("partial", {"receipt_id": task["receipt_id"], "results": {"I1": _l2_reply(item)}}),
        ]:
            path.write_text(json.dumps(value), encoding="utf-8")
            before = path.read_bytes()
            info = dispatch.status(self.out)
            self.assertEqual(info["validation"], "receipt_only")
            self.assertEqual(info["counts"][kind], 1)
            self.assertEqual(info["needs_import"], [shard["shard_id"]])
            self.assertFalse(dispatch.resume(self.out)["shards"])
            self.assertEqual(path.read_bytes(), before)
        missing = self.import_l2()["retry_shards"]
        self.assertEqual(len(missing), 2)
        self.assertTrue(all(item["item_id"] not in task["item_ids"] for task in missing))
        info = dispatch.status(self.out)
        self.assertEqual(info["counts"]["returned"], 1)
        self.assertEqual(info["counts"]["retry_pending"], 2)

    def test_follow_the_active_review_and_l3_without_reissuing_a_scored_run(self):
        shard, = self.export()["shards"]
        item, = bridge._read_json(shard["input_path"])["items"]
        answer = _l2_reply(item)
        answer["episodes"][0]["events"].append(dict(event_type="delegation_scope",
            turn_indices=[1], target="banner", evidence_note="synthetic-private-body"))
        _receipt(shard, {item["item_id"]: answer})
        review = self.import_l2()
        self.assertEqual(review["status"], "needs_action_review")
        self.assertEqual(dispatch.status(self.out)["stage"], "action_review")
        with self.assertRaises(ValueError):
            dispatch.resume(self.out, stage="l2")
        self.assertEqual(len(dispatch.resume(self.out, stage="action_review")["shards"]), 1)
        with self.assertRaisesRegex(ValueError, "in flight"):
            self.import_l2()
        self.answer(review["shards"][0], lambda _: {"items": [{"id": 0, "remove": []}]})
        l3 = self.import_l2()
        self.assertEqual(dispatch.resume(self.out)["stage"], "l3")
        with self.assertRaisesRegex(ValueError, "in flight"):
            self.import_l2()
        with self.assertRaisesRegex(ValueError, "in flight"):
            bridge.import_l3_and_score(self.snap, self.out, judge_model="mock", install_id_enabled=False)
        for task in l3["shards"]:
            self.answer(task, _l3_reply)
        self.assertEqual(dispatch.status(self.out)["next"], "import-l3-score")
        bridge.import_l3_and_score(self.snap, self.out, judge_model="mock", install_id_enabled=False)
        self.assertEqual(dispatch.status(self.out)["completion"], "completed")
        self.assertEqual(dispatch.resume(self.out)["next"], "done")
        fresh = bridge.export_l2_shards(self.snap, self.out, judge_model="mock")
        self.assertEqual(dispatch.status(self.out)["run_id"], fresh["binding"]["run_id"])

    def test_untracked_legacy_missing_receipts_require_host_confirmation(self):
        plan = self.export()
        for field in ("receipt_id", "read_paths", "page_count", "page_bytes"):
            del plan["shards"][0][field]
        bridge._atomic_write_json(self.out / "l2_manifest.json", plan)
        self.assertEqual(dispatch.status(self.out)["untracked"], ["shard_0000"])
        self.assertEqual(dispatch.resume(self.out)["next"], "check_host")
        task, = dispatch.resume(self.out, confirmed_idle=True)["shards"]
        self.assertEqual(task["input_path"], plan["shards"][0]["input_path"])
        self.assertEqual(dispatch.resume(self.out, confirmed_idle=True)["shards"], [])

    def test_damaged_ledger_and_modified_input_fail_closed(self):
        plan = self.export()
        task, = dispatch.resume(self.out)["shards"]
        path = Path(task["output_path"]).parent / "dispatch.json"
        data = json.loads(path.read_bytes())
        data["claims"][task["shard_id"]]["input"] = "wrong"
        path.write_text(json.dumps(data), encoding="utf-8")
        with self.assertRaises(ValueError):
            dispatch.resume(self.out)
        path.write_text("null", encoding="utf-8")
        with self.assertRaises(ValueError):
            dispatch.status(self.out)
        path.unlink()
        Path(plan["shards"][0]["input_path"]).write_text("{}", encoding="utf-8")
        with self.assertRaises(ValueError):
            dispatch.resume(self.out)

    def test_cli_pause_and_stop_cannot_issue_work(self):
        _write_snapshot(self.snap, [_make_canonical_session("mock", "s", [_make_turn(1, "prepare")])])
        state = confirm_fixture(self.snap, self.out, host="mock")
        self.cli("export-l2", "--snapshot", str(self.snap), "--judge-model", "mock")
        state["revision"] = {"quote_id": "pending", "status": "needs_budget_confirmation",
                             "proposed_high": 99999}
        budget.save(self.out / budget.FILE, state)
        notice = self.cli("status")
        self.assertEqual((notice["quote_id"], notice["next"]), ("pending", "confirm-budget"))
        with self.assertRaises(run_usage.BudgetPause):
            dispatch.resume(self.out)
        self.assertEqual(self.cli("resume", code=3)["quote_id"], "pending")
        budget.confirm(self.out, "pending", budget.STOP)
        self.assertEqual(self.cli("status")["next"], "stopped")
        with self.assertRaises(ValueError):
            self.cli("resume")
