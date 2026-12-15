import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from zipfile import ZipFile

from scripts.build_trial_kit import build


class MetricsTrial(unittest.TestCase):
    def test_distributed_app_writes_a_priced_five_section_summary_in_app_data(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            kit = build(root/"share.zip")
            self.assertEqual(kit.read_bytes(), build(root/"again.zip").read_bytes())
            appdir, launch, home = root/"app", root/"launch", root/"home"
            appdir.mkdir()
            launch.mkdir()
            with ZipFile(kit) as outer:
                self.assertEqual(set(outer.namelist()), {"else-human-bench.pyz","README.md"})
                app = appdir/"else-human-bench.pyz"
                app.write_bytes(outer.read(app.name))
            with ZipFile(io.BytesIO(app.read_bytes())) as inner:
                names = set(inner.namelist())
                self.assertEqual({n.split("/")[0] for n in names},
                                 {"__main__.py","cli.py","parsers","pipeline","metrics","config","scripts"})
                self.assertEqual({n for n in names if n.endswith(".json")},
                                 {"config/openrouter-prices.json"} | {
                                     "config/native-prices/"+vendor+".json" for vendor in
                                     ("anthropic","deepseek","moonshot","openai")})
            path = home/".claude/projects/demo/trial.jsonl"
            path.parent.mkdir(parents=True)
            rows = [
                {"type":"user","uuid":"u","promptId":"p","sessionId":"trial",
                 "timestamp":"2026-05-29T08:00:00Z","message":{"role":"user","content":"read"}},
                {"type":"assistant","uuid":"a","parentUuid":"u","sessionId":"trial","timestamp":"2026-05-29T08:00:01Z",
                 "message":{"id":"m","role":"assistant","model":"claude-opus-4-8",
                            "content":[{"type":"tool_use","name":"Read","id":"c","input":{"file_path":"x.txt"}}],
                            "usage":{"input_tokens":1000000,"cache_creation_input_tokens":0,
                                     "cache_read_input_tokens":0,"output_tokens":0}}},
                {"type":"user","uuid":"r","parentUuid":"a","sourceToolAssistantUUID":"a","promptId":"p","sessionId":"trial",
                 "timestamp":"2026-05-29T08:00:02Z","message":{"role":"user",
                 "content":[{"type":"tool_result","tool_use_id":"c","content":"done"}]}}
            ]
            path.write_text("".join(json.dumps(r)+"\n" for r in rows))
            offline = """
import runpy, sys, zoneinfo
zoneinfo.reset_tzpath(())
def check(event,args):
    if event.startswith('socket.'):
        raise RuntimeError('Unexpected network activity')
sys.addaudithook(check)
sys.argv=sys.argv[1:]
runpy.run_path(sys.argv[0],run_name='__main__')
"""
            proc = subprocess.run([sys.executable,"-I","-S","-c",offline,str(app),"--offline",
                                   "--home",str(home)],cwd=launch,capture_output=True,
                                  env={**os.environ,"HOME":str(root),"USERPROFILE":str(root),"XDG_CACHE_HOME":str(root/"cache")})
            self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "replace"))
            from unittest.mock import patch
            from pipeline.local_paths import storage_root
            with patch("pathlib.Path.home", return_value=root):
                out = storage_root()/"outputs/local"
            self.assertFalse((launch/"outputs").exists())
            card = json.loads((out/"card_summary.json").read_bytes())
            raw = json.loads((out/"raw_telemetry.json").read_bytes())
            self.assertTrue(all("M"+str(i) in raw for i in range(1,6)))
            self.assertEqual(list(card), ["报告","使用规模","指令与执行","项目与文件","并行工作","积累与复用"])
            self.assertEqual(card["使用规模"]["已定价部分估算金额（美元）"],5)
            self.assertEqual(raw["M2"]["native_runs"]["total"]["observed_steps"],1)
            self.assertIn(b"card_summary.json",proc.stdout)
            manifest = json.loads((out/"manifest.json").read_bytes())
            for name, info in manifest["files"].items():
                self.assertEqual(hashlib.sha256((out/name).read_bytes()).hexdigest(),info["sha256"])
            self.assertTrue(all(row["passed"] for row in json.loads((out/"validation.json").read_bytes())))
            self.assertFalse((appdir/"outputs").exists())
