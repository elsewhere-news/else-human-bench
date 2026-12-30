"""Fictional line-limited host, short receipts, retries and legacy imports."""
import json
from pathlib import Path
import tempfile
import unittest

from semantic import subagent_bridge as bridge, worker_pages
from tests.test_outbound_redaction import token


class WorkerPages(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.item = {"item_id": "long-id-" + "7f" * 32, "target_key": "session:1", "prompt": "hello",
                     "expected_turn_indices": [1]}

    def make(self, stage="l2", run="1", **fields):
        binding = bridge._binding(stage, "fiction", "a" * 64, run * 32)
        shards = bridge._write_shards(self.root, [{**self.item, **fields}], binding, 38000, 1)
        return {"binding": binding, "shards": shards}, shards[0]

    def read(self, shard):
        pages = []
        self.assertEqual(shard["page_count"], len(shard["read_paths"]))
        for file in shard["read_paths"]:
            raw = Path(file).read_bytes()
            self.assertLessEqual(len(raw), worker_pages.PAGE_BYTES)
            self.assertLessEqual(len(raw.splitlines()), 300)
            pages.append(raw[:50000].decode("utf-8"))
        text = "".join(pages)
        self.assertNotIn("input_sha256", text)
        self.assertNotIn("binding", text)
        self.assertIn(shard["receipt_id"], pages[-1])
        return text

    def test_long_utf8_single_line_and_escaped_newlines_round_trip(self):
        text = '材料🌳"\\' * 17000 + "\n下一行\n" * 2200
        for stage, extra in [("l2", {}), ("l3", {"candidates": [{"check_id": "D3-C2"}]})]:
            with self.subTest(stage=stage):
                manifest, shard = self.make(stage, prompt=text, **extra)
                self.assertTrue(shard["needs_multi_read"])
                self.assertGreater(shard["page_count"], 6)
                self.assertGreater(max(map(len, Path(shard["input_path"]).read_bytes().splitlines())), 50000)
                view = self.read(shard)
                body = view.split('\n\n{\n  "shard_id"', 1)[1].split("\n\n材料结束。", 1)[0]
                item, = json.loads('{\n  "shard_id"' + body)["items"]
                self.assertEqual("".join(item["prompt_parts"]), text)
                self.assertEqual(item["item_id"], "I1")
                self.assertNotIn(self.item["item_id"], view)
                self.assertEqual(bridge._read_shards(manifest, self.root)[0][self.item["item_id"]]["prompt"], text)

    def test_read_views_use_clean_packet_and_only_bound_pages(self):
        secret = token("fictional")
        manifest, shard = self.make(prompt=secret)
        view = self.read(shard)
        self.assertNotIn(secret, view)
        self.assertIn("REDACTED", view)
        page = Path(shard["read_paths"][0])
        page.write_bytes(page.read_bytes() + b"extra")
        with self.assertRaisesRegex(ValueError, "page"):
            bridge._read_shards(manifest, self.root)
        page.unlink()
        with self.assertRaisesRegex(ValueError, "page"):
            bridge._read_shards(manifest, self.root)

    def test_canary_and_action_review_use_the_same_read_contract(self):
        canary = bridge.export_canary_pack(self.root, judge_model="fiction", canary_cache_path=None)
        for stage in ("l2", "l3"):
            self.read(canary[stage + "_shards"][0])
        for mode in ("overlap", "method", "action"):
            manifest, shard = self.make("action_review", mode=mode, prompt='[{"id":0,"claims":["L1"]}]')
            text = self.read(shard)
            self.assertIn('"receipt_id"', text)
            self.assertIn('"remove"' if mode != "overlap" else '"direction"', text)
            bridge._read_shards(manifest, self.root)

    def test_short_receipts_reject_stale_mixed_and_unknown_ids(self):
        _, old = self.make(run="1")
        manifest, shard = self.make(run="2")
        path = Path(shard["output_path"])
        answer = {"receipt_id": shard["receipt_id"], "results": {"I1": {"reason": "ok"}}}
        invalid = [dict(results=answer["results"]), {**answer, "receipt_id": old["receipt_id"]},
                   {**answer, "receipt_id": shard["receipt_id"][:-1]}, {**answer, "results": {"I2": {}}},
                   {**answer, "binding": shard["binding"]}]
        for reply in invalid:
            path.write_text(json.dumps(reply), encoding="utf-8")
            _, results, issues = bridge._read_shards(manifest, self.root)
            self.assertFalse(results)
            self.assertIn(self.item["item_id"], issues)
            self.assertEqual(json.loads(path.read_bytes()), reply)
        path.write_text(json.dumps(answer), encoding="utf-8")
        _, results, issues = bridge._read_shards(manifest, self.root, read_only=True)
        self.assertEqual(json.loads(path.read_bytes()), answer)
        self.assertEqual(results, {self.item["item_id"]: {"reason": "ok"}})
        self.assertFalse(issues)
        bridge._read_shards(manifest, self.root)
        self.assertEqual(json.loads(path.read_bytes()), {"binding": shard["binding"], "results": results})
        self.assertEqual(bridge._read_shards(manifest, self.root)[1], results)

    def test_legacy_packets_still_require_original_binding(self):
        manifest, shard = self.make()
        reply = {"receipt_id": shard["receipt_id"], "results": {"I1": {}}}
        for key in ("receipt_id", "read_paths", "page_count", "page_bytes"):
            shard.pop(key)
        path = Path(shard["output_path"])
        path.write_text(json.dumps(reply), encoding="utf-8")
        self.assertFalse(bridge._read_shards(manifest, self.root)[1])
        legacy = {"binding": shard["binding"], "results": {self.item["item_id"]: {}}}
        path.write_text(json.dumps(legacy), encoding="utf-8")
        self.assertEqual(bridge._read_shards(manifest, self.root)[1], legacy["results"])
