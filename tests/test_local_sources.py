"""Fictional filesystem fixtures. Do not require a cloud account or mount a volume."""
from __future__ import annotations

import ast
import contextlib
import io
import json
import os
from pathlib import Path
import runpy
import sqlite3
import stat
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import zipfile

from parsers import _source_io as source_io
from parsers._local_sqlite import read_database
from parsers.registry import collect
from pipeline import local_paths as local, local_volumes
from pipeline.snapshot_policy import require_current
from scripts import audit_snapshot_credentials, build_report, run_semantic_eval, subagent_bridge, submit_anonymous
from semantic.cache import SemanticCache
from semantic.context_builder import build_session_view, load_snapshot_sessions
from semantic.l2_segmenter import plan_l2_windows
from semantic.sampler import plan_semantic_sample
from semantic.subagent_bridge import _read_shards

ROOT = Path(__file__).absolute().parents[1]
ENTRY = runpy.run_path(str(ROOT / "else-human-bench"))["main"]
STAMP = "2026-05-01T12:00:00Z"
ROLE = {"session_id": "role", "messages": [{"role": "user", "content": "unconfirmed-text", "timestamp": STAMP}]}
EXPORT = [{"id": "shared", "mapping": {"m": {"parent": None, "message": {
    "id": "m", "author": {"role": "user"}, "create_time": 1770000000, "content": {"parts": ["team-text"]}}}}}]


def write(path, body="{}"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body if isinstance(body, str) else json.dumps(body), encoding="utf-8")
    return path


def native(home, name="one", text="own text"):
    return write(home / ".claude/projects/example" / (name + ".jsonl"),
                 json.dumps({"type": "user", "uuid": name, "timestamp": STAMP, "message": {"content": text}}) + "\n")


def prompt_markers(folder):
    sessions, raw, _ = load_snapshot_sessions(folder)
    sample = plan_semantic_sample(sessions, raw_telemetry=raw)
    return "\n".join(w["prompt"] for row in sample.selected_sessions
                     for part in plan_l2_windows(build_session_view(sessions, row))
                     for w in part.get("windows", ()))


class LocalSources(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name).resolve()
        self.home = self.root / "user"
        self.home.mkdir()
        self.out = self.root / "out"
        env = {key: os.environ[key] for key in ("PATH", "SYSTEMROOT", "WINDIR", "LANG") if key in os.environ}
        env.update(HOME=str(self.home), USERPROFILE=str(self.home), XDG_CACHE_HOME=str(self.root / "cache"))
        ctx = patch.dict(os.environ, env, clear=True)
        ctx.start()
        self.addCleanup(ctx.stop)

    def cli(self, *extra, home=None, output=None, metrics=False):
        output = output or self.out
        argv = ["--home", str(home or self.home), "--offline", "--output", str(output), *map(str, extra)]
        if not metrics:
            argv.append("--l1-only")
        with contextlib.redirect_stdout(io.StringIO()):
            ENTRY(argv)
        return output

    @contextlib.contextmanager
    def untouched(self, *roots, allow_attributes=False):
        """Reject contact at the syscall boundary, not just inclusion in final counts."""
        real_open, real_lstat, real_scan = os.open, os.lstat, os.scandir
        real_path_open = io.open
        def verify(value):
            if isinstance(value, (str, bytes, os.PathLike)):
                p = Path(os.fsdecode(value))
                if any(p.is_relative_to(root) for root in roots):
                    self.fail("Unexpected filesystem contact: " + str(p.relative_to(self.root)))
        def guard(fn):
            def checked(value, *args, **kwargs):
                verify(value)
                return fn(value, *args, **kwargs)
            return checked
        with contextlib.ExitStack() as stack:
            if not allow_attributes:
                stack.enter_context(patch("os.lstat", guard(real_lstat)))
                stack.enter_context(patch("os.stat", guard(os.stat)))
                if os.name == "nt":
                    stack.enter_context(patch.object(local_volumes, "windows_attributes", guard(local_volumes.windows_attributes)))
            stack.enter_context(patch("os.open", guard(real_open)))
            stack.enter_context(patch("os.scandir", guard(real_scan)))
            stack.enter_context(patch("io.open", guard(real_path_open)))
            stack.enter_context(patch.object(local, "_open_fd", guard(local._open_fd)))
            yield

    def link(self, path, target):
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            path.symlink_to(target, target_is_directory=target.is_dir())
        except OSError as exc:
            if os.name == "nt" and getattr(exc, "winerror", 0) == 1314:
                self.skipTest("Symlink privilege unavailable on this worker")
            raise
        return path

    def test_default_skips_ordinary_folders_before_stat_and_retains_unknown_local_clients(self):
        excluded = ("WPSDrive", "Desktop", "Downloads", "Documents", "project", "OneDrive - Company",
                    "Library/CloudStorage", ".cache", "Library/Mobile Documents", "Dropbox")
        for name in excluded:
            write(self.home / name / "sessions/conversations.json", EXPORT)
            write(self.home / name / "finance.json")
            write(self.home / name / "Cache/Cache_Data/example_0")
        write(self.home / ".new-agent/sessions/example.json", ROLE)
        native(self.home)
        with self.untouched(*(self.home / folder for folder in excluded)):
            self.cli()
        text = prompt_markers(self.out)
        self.assertIn("own text", text)
        self.assertIn("unconfirmed-text", text)  # only the dedicated local session store
        self.assertNotIn("team-text", text)

    def test_no_arbitrary_browser_cache_sweep_even_when_enabled(self):
        from tests.test_claude_chat import cache, msg, ORG, SID
        unrelated = self.home / "Library/Caches/Unrelated"
        write(unrelated / "Default/Cache/Cache_Data/misc_0")
        supported = self.home / "Library/Caches/Google/Chrome/Default/Cache/Cache_Data"
        cache(supported / "chat_0", f"https://claude.ai/api/organizations/{ORG}/chat_conversations/{SID}",
              dict(uuid=SID, chat_messages=[msg("u", "human", 1, "web-text")]))
        with self.untouched(unrelated, supported):
            self.cli()
        self.assertNotIn("web-text", prompt_markers(self.out))
        with self.untouched(unrelated):
            self.cli("--include-browser-data", output=self.root / "opted")
        self.assertIn("web-text", prompt_markers(self.root / "opted"))

    def test_no_follow_native_root_or_leaf_or_sqlite(self):
        offsite = self.root / "redirected"
        write(offsite / "sessions/fake.jsonl")
        external = write(offsite / "leaf.jsonl")
        self.link(self.home / ".codex", offsite)
        self.link(self.home / ".claude/projects/example/external.jsonl", external)
        self.link(self.home / ".hermes/state.db", external)
        native(self.home)
        with self.untouched(offsite), patch.object(sqlite3, "connect", side_effect=AssertionError("unexpected DB")):
            records, audit = collect(self.home, [], self.out)
        self.assertEqual(len(records), 1)
        self.assertTrue({"link", "reparse_point"} & audit["discovery"]["safety_skips"].keys())

    def test_nested_mount_is_rejected_before_stat(self):
        path = native(self.home)
        original = local_volumes.blocked_volume
        def blocked(p):
            return p.is_relative_to(path.parent) or original(p)
        with patch.object(local_volumes, "blocked_volume", blocked), self.untouched(path.parent):
            rows, report = collect(self.home, [], self.out)
        self.assertFalse(rows)
        self.assertTrue(report["discovery"]["safety_skips"]["remote_or_unknown_volume"])

    def test_cloud_placeholder_file_and_parent_are_never_opened(self):
        path = native(self.home)
        original = os.lstat
        for root in (path, path.parent):
            for flag, value in (("st_flags", 0x40000000), ("st_file_attributes", 0x1000),
                                ("st_file_attributes", 0x40000), ("st_file_attributes", 0x400000),
                                ("st_file_attributes", 0x400)):
                def metadata(p, *args, **kwargs):
                    result = original(p, *args, **kwargs)
                    if Path(p) == root:
                        return SimpleNamespace(st_mode=result.st_mode, **{flag: value})
                    if Path(p).is_relative_to(root):
                        self.fail("Reached a child of an online-only directory")
                    return result
                with self.subTest(flag=flag, value=value, root=root), patch("os.lstat", metadata), \
                        self.untouched(root, allow_attributes=True):
                    records, audit = collect(self.home, [], self.out)
                    self.assertFalse(records)
                    self.assertTrue(audit["discovery"]["safety_skips"])

    def test_known_synced_paths_are_rejected_before_inspection(self):
        os.environ["OneDriveCommercial"] = str(self.root/"renamed-company-docs")
        for name in ("WPSDrive", "WPS Cloud Files", "WPS云盘", "企业网盘", "Box Drive", "Google Drive",
                     "OneDrive - Example", "renamed-company-docs", "iCloud Drive", "CloudStorage", "Dropbox (Team)"):
            folder = self.root / name
            with self.subTest(name=name), self.untouched(folder), self.assertRaisesRegex(ValueError, "sync_folder"):
                local.checked(folder / "data.json")
        for path in (r"\\host\share\file", r"\\?\UNC\host\share\folder", "//server/share/file"):
            with self.assertRaisesRegex(ValueError, "network_or_device"):
                local.checked(path)

    def test_exclusions_apply_to_native_files_and_env_roots(self):
        root = self.root / "configured"
        kept = native(self.home)
        write(root / "sessions/fake.jsonl")
        os.environ.update(CODEX_HOME=str(root), XDG_DATA_HOME=str(root))
        with self.untouched(root, kept):
            self.cli("--exclude", root, "--exclude", kept)
        self.assertEqual(prompt_markers(self.out), "")
        coverage = json.loads((self.out/"coverage_report.json").read_bytes())
        self.assertGreaterEqual(coverage["discovery"]["safety_skips"]["excluded_root"], 2)
        self.assertNotIn("configured", json.dumps(coverage["discovery"]["safety_skips"]))

    def test_environment_only_checks_dedicated_client_subdirectories(self):
        data = self.root / "external-data"
        plain = write(data / "business.csv", "unrelated")
        unknown = write(data / "work/sessions/task.json", ROLE)
        fake = write(data / "operations.db")
        relocated = self.root / "custom-claude"
        write(relocated / "projects/example/session.jsonl", native(self.home).read_bytes().decode().replace("own text", "relocated"))
        os.environ.update(CLAUDE_CONFIG_DIR=str(relocated), XDG_DATA_HOME=str(data), XDG_STATE_HOME=str(data))
        with self.untouched(plain, unknown, fake):
            self.cli()
        self.assertIn("relocated", prompt_markers(self.out))

    def test_sources_only_has_no_contact_with_default_or_configured_stores(self):
        native(self.home)
        custom = self.root / "custom"
        write(custom / "sessions/sample.jsonl")
        os.environ.update(CODEX_HOME=str(custom), XDG_CONFIG_HOME=str(custom), WORKBUDDY_CONFIG_DIR=str(custom))
        selected = write(self.root / "personal.json", ROLE)
        with self.untouched(self.home, custom):
            self.cli("--sources-only", "--personal-export", selected)
        self.assertIn("unconfirmed-text", prompt_markers(self.out))
        self.assertNotIn("own text", prompt_markers(self.out))
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            self.cli("--sources-only")
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            self.cli("--personal-export", custom)

    def test_home_copy_does_not_resolve_live_native_roots(self):
        home = self.root/"copy"
        native(home)
        with self.untouched(self.home / ".codex", self.home / ".claude"):
            self.cli(home=home)
        self.assertIn("own text", prompt_markers(self.out))

    def test_single_database_does_not_expand_to_siblings_or_parent(self):
        store = self.root / "store"
        store.mkdir()
        database = store / "state_5.sqlite"
        with contextlib.closing(sqlite3.connect(database)) as db:
            db.execute("CREATE TABLE threads(id text)")
        write(store / "sessions/extra.jsonl")
        write(store / "thread_history_1.sqlite")
        with self.untouched(store/"sessions", store/"thread_history_1.sqlite", store/"state_5.sqlite-wal"):
            self.cli("--sources-only", "--source", database)
        self.assertFalse(prompt_markers(self.out))

    def test_single_wire_cannot_pull_in_unselected_metadata(self):
        folder = self.root / "outside"
        state = write(folder / "state.json")
        wire = write(folder / "agents/main/wire.jsonl", {"protocol_version":"1.4","type":"metadata"})
        with self.untouched(state):
            self.cli("--sources-only", "--source", wire)

    def test_zip_json_and_directory_are_not_owner_evidence(self):
        folder = self.root / "shared"
        source = write(folder / "conversations.json", EXPORT)
        other = write(folder / "conversation-sample.json", ROLE)
        z = folder / "archive.zip"
        with zipfile.ZipFile(z, "w") as archive:
            archive.writestr("exports/conversations.json", source.read_bytes())
        for i, path in enumerate([source, other, z, folder]):
            with self.subTest(source=path):
                out = self.cli("--sources-only", "--source", path, output=self.root / str(i))
                self.assertFalse(prompt_markers(out))
                coverage = json.loads((out/"coverage_report.json").read_bytes())
                self.assertGreater(coverage["measurement"]["unverified_owner_human_turns"], 0)
                for p in out.iterdir():
                    self.assertNotIn(b"team-text", p.read_bytes())
                    self.assertNotIn(b"unconfirmed-text", p.read_bytes())
        for i, path in enumerate([source, z]):
            out = self.cli("--sources-only", "--personal-export", path, output=self.root / f"confirmed-{i}")
            self.assertIn("team-text", prompt_markers(out))

    def test_openclaw_deleted_backups_and_reset_do_not_reenter_via_discovery(self):
        folder = self.home / ".openclaw/agents/main/sessions"
        blocked = []
        for marker in ("deleted", "bak", "backup", "reset", "regular"):
            name = marker + ".jsonl" + (("." + marker + ".2026") if marker != "regular" else "")
            body = [dict(type="session", id=marker, version=3, timestamp=STAMP), dict(type="message",
                id="m", timestamp=STAMP, message={"role":"user", "content":marker + "-text"})]
            path = write(folder / name, "".join(json.dumps(r) + "\n" for r in body))
            if marker != "regular":
                blocked.append(path)
        with self.untouched(*blocked):
            self.cli("--source", folder)
        text = prompt_markers(self.out)
        self.assertIn("regular-text", text)
        for name in ("deleted", "backup", "bak", "reset"):
            self.assertNotIn(name + "-text", text)

    def test_database_group_checks_all_sidecars_before_sqlite(self):
        db = write(self.root / "stock.sqlite")
        for suffix in ("-wal", "-journal", "-shm"):
            target = write(self.root / ("actual" + suffix))
            link = self.link(Path(str(db) + suffix), target)
            with self.subTest(suffix=suffix), self.untouched(target), \
                    patch.object(sqlite3, "connect", side_effect=AssertionError("opened unsafe database")):
                with self.assertRaises(local.BlockedPath), read_database(db, {}):
                    self.fail("entered untrusted DB")
            link.unlink()

    def test_database_size_and_archive_expansion_caps(self):
        db = write(self.root / "state.db", "abcdef")
        write(Path(str(db) + "-wal"), "xy")
        with patch.object(source_io, "WAL_COPY_LIMIT", 7), self.assertRaisesRegex(OSError, "wal_copy_limit"):
            with read_database(db, {}):
                self.fail("Oversized WAL accepted")
        z = self.root / "export.zip"
        with zipfile.ZipFile(z, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("conversations.json", json.dumps(EXPORT))
            archive.writestr("extra", "0" * 100_000)
        with patch.object(source_io, "ARCHIVE_LIMIT", 10_000), \
                patch.object(zipfile.ZipFile, "open", side_effect=AssertionError("archive member opened")):
            self.cli("--personal-export", z)
        self.assertFalse(prompt_markers(self.out))
        report = json.loads((self.out/"coverage_report.json").read_bytes())
        self.assertEqual(report["discovery"]["safety_skips"]["archive_limit"], 1)

    def test_all_personal_outputs_fail_before_writing_in_sync_location(self):
        folder = self.home / "OneDrive - Team" / "bench"
        with self.untouched(folder.parent):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                self.cli(output=folder/"snapshot")
            for fn, args in (
                (submit_anonymous.main, ["--eval-dir", folder, "--record-consent", "local_only"]),
                (run_semantic_eval.main, ["--snapshot", self.root, "--output", folder]),
                (subagent_bridge.main, ["export-canary", "--output", folder, "--judge-model", "fixture"]),
                (build_report.main, ["--eval-dir", self.root, "--html-out", folder/"page.html"]),
                (submit_anonymous.main, ["--file", folder/"anonymous_submission.json", "--preview"]),
            ):
                with self.subTest(stage=fn.__module__), self.assertRaisesRegex(ValueError, "sync_folder"):
                    fn(list(map(str, args)))
            with self.assertRaisesRegex(ValueError, "sync_folder"):
                SemanticCache(folder/"cache.sqlite")
        self.assertFalse(folder.parent.exists())

    def test_new_run_folder_is_private_and_never_in_checkout(self):
        with self.untouched(self.home/".codex", self.home/".claude"):
            result = io.StringIO()
            with contextlib.redirect_stdout(result):
                ENTRY(["--new-run-dir"])
        folder = Path(result.getvalue().strip())
        self.assertTrue(folder.is_relative_to(self.home))
        self.assertFalse(folder.is_relative_to(Path.cwd()))
        self.assertEqual(list(folder.iterdir()), [])
        if os.name == "posix":
            self.assertEqual(folder.stat().st_mode & 0o077, 0)
        with self.assertRaisesRegex(ValueError, "redirectable_output"):
            local.artifact(self.home / "Desktop" / "reports")
        with self.assertRaisesRegex(ValueError, "redirectable_output"):
            local.artifact(self.home / "Documents" / "reports")

    def test_cache_and_output_directory_links_blocked(self):
        shared = self.root / "shared"
        shared.mkdir()
        alias = self.link(self.root/"alias", shared)
        with self.untouched(shared):
            with self.assertRaises(ValueError):
                submit_anonymous._record_consent(alias/"evaluation", "local_only", None)
            with self.assertRaises(ValueError):
                SemanticCache(alias/"cache.sqlite")
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                self.cli(output=alias/"snapshot")
        self.assertEqual(list(shared.iterdir()), [])

    def test_prior_snapshot_cannot_redirect_its_manifest(self):
        native(self.home)
        self.cli()
        manifest = self.out/"manifest.json"
        moved = self.root/"moved"
        manifest.rename(moved)
        self.link(manifest, moved)
        with self.untouched(moved):
            with self.assertRaises(ValueError):
                load_snapshot_sessions(self.out)
            with self.assertRaises(ValueError):
                audit_snapshot_credentials.audit_snapshot(self.out)
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                self.cli()

    def test_offline_audit_ignores_unlisted_and_arbitrary_files(self):
        native(self.home)
        self.cli()
        unexpected = write(self.out/"unrelated.json", "not-json")
        extra = write(self.out/"unexpected.txt", "unrelated")
        with self.untouched(unexpected, extra):
            self.assertEqual(audit_snapshot_credentials.audit_snapshot(self.out), {})

    def test_historical_snapshot_available_locally_but_cannot_create_model_requests(self):
        canonical = write(self.out/"canonical_sessions.jsonl", {"client": "mock", "session_id": "old", "turns": []})
        write(self.out/"manifest.json", {"project": "else human bench", "l1_revision": 6, "files": {}})
        self.assertEqual(len(load_snapshot_sessions(self.out)[0]), 1)
        with patch.object(run_semantic_eval, "resolve_routed_backends", side_effect=AssertionError("model routing")), \
                self.untouched(canonical):
            for command, args in (
                (run_semantic_eval.main, ["--output", str(self.root/"eval")]),
                (subagent_bridge.main, ["export-l2", "--output", str(self.root/"eval"), "--judge-model", "mock"]),
                (build_report.main, ["--eval-dir", str(self.root/"eval"), "--export-review"]),
            ):
                with self.subTest(command=command.__module__), self.assertRaisesRegex(ValueError, "new snapshot"):
                    command([*args, "--snapshot", str(self.out)])
        self.assertFalse((self.root/"eval").exists())

    def test_current_manifest_and_unverified_owner_guard(self):
        native(self.home)
        self.cli()
        require_current(self.out)
        write(self.out/"canonical_sessions.jsonl", {"client":"mock", "session_id":"bad", "turns":[],
                                                        "ownership_status":"unverified"})
        with self.assertRaisesRegex(ValueError, "unverified author"):
            load_snapshot_sessions(self.out)

    def test_gui_rejects_foreign_manifest_paths_before_open(self):
        foreign = self.root/"other"
        inp = write(foreign/"shard_0000.json", "not a shard")
        shard = {"input_path": str(inp), "output_path": str(foreign/"shard_0000_out.json"), "shard_id":"shard_0000"}
        binding = {"run_id": "e"*32, "stage":"l2"}
        with self.untouched(foreign), self.assertRaisesRegex(ValueError, "outside the active run"):
            _read_shards({"binding":binding, "shards":[shard]}, self.out)

    def test_no_unverified_payloads_written_to_evidence_database(self):
        filename = self.root / "conversations.json"
        write(filename, {"messages":[ROLE["messages"][0], {"role":"assistant", "content":"answer",
              "tool_calls":[{"id":"c", "function":{"name":"Read", "arguments":{"private":"x"*40000}}}]}]})
        self.cli("--source", filename)
        with contextlib.closing(sqlite3.connect(self.out / "tool_evidence.sqlite")) as db:
            self.assertEqual(db.execute("select count(*) from payloads").fetchone(), (0,))
        self.assertEqual((self.out / "unattributed_sessions.jsonl").read_bytes(), b"")

    @unittest.skipUnless(os.name == "posix", "POSIX special files")
    def test_fifo_and_hard_links_excluded_before_open(self):
        folder = self.home/".claude/projects/example"
        folder.mkdir(parents=True)
        fifo, hard = folder/"pipe.jsonl", folder/"linked.jsonl"
        os.mkfifo(fifo)
        os.link(write(self.root/"out-of-scope", "no"), hard)
        with self.untouched(fifo, hard, allow_attributes=True):
            rows, audit = collect(self.home, [], self.out)
        self.assertFalse(rows)
        self.assertEqual(audit["discovery"]["safety_skips"]["special_file"], 1)
        self.assertEqual(audit["discovery"]["safety_skips"]["multiple_links"], 1)

    @unittest.skipUnless(os.name == "nt", "Windows junction")
    def test_native_windows_junction(self):
        import subprocess
        external = self.root / "other-volume"
        write(external / "sessions/test.jsonl")
        subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(self.home / ".codex"), str(external)],
                       capture_output=True, check=True)
        with self.untouched(external):
            rows, audit = collect(self.home, [], self.out)
        self.assertFalse(rows)
        self.assertIn("reparse_point", audit["discovery"]["safety_skips"])

    def test_offline_CLI_does_not_touch_cloud_price_cache(self):
        native(self.home)
        target = self.root / "WPSDrive" / "cache"
        os.environ["XDG_CACHE_HOME"] = str(target)
        with self.untouched(target.parent):
            self.cli(metrics=True)
        self.assertFalse(target.parent.exists())
        self.assertIn("own text", prompt_markers(self.out))
        self.assertIn("cache_path_unavailable", (self.out/"raw_telemetry.json").read_text(encoding="utf-8"))

    def test_linux_mounts_exclude_network_fuse_autofs_bind_and_unknown(self):
        entries = ["1 1 8:1 / / rw - ext4 disk rw",
                   "2 1 8:2 / /home rw - xfs local rw",
                   r"3 2 0:2 / /home/user/team\040files rw - cifs server rw",
                   "4 2 0:3 / /home/user/unknown rw - example server rw",
                   "5 2 0:4 / /home/user/drive rw - fuse.wps device rw",
                   "6 2 0:5 / /home/user/auto rw - autofs none rw",
                   "7 2 0:6 /other /home/user/alias rw - ext4 disk rw",
                   "8 2 0:7 / /home/user/net rw - nfs4 network ro"]
        self.assertEqual(local_volumes.linux_mounts(entries),
                         {"/home/user/" + name for name in ("team files", "unknown", "drive", "auto", "alias", "net")})
        with self.assertRaises(OSError):
            local_volumes.linux_mounts([])

    def test_uncertain_platform_and_placeholder_errors_are_closed(self):
        with patch.object(local_volumes, "_process_policy", side_effect=OSError("unavailable")):
            with self.assertRaisesRegex(ValueError, "remote_or_unknown_volume"):
                local.checked(self.home)
        for mask in (0x400, 0x1000, 0x40000, 0x400000, 0x401000):
            self.assertTrue(local_volumes.windows_reason(mask))
        self.assertFalse(local_volumes.windows_reason(0x20))

    def test_native_readers_cannot_bypass_source_interface(self):
        direct = {"is_file", "is_dir", "stat", "lstat", "resolve", "glob", "rglob", "iterdir",
                  "read_bytes", "read_text", "scandir", "walk", "listdir", "is_symlink", "open"}
        violations = []
        for path in (ROOT / "parsers").glob("*.py"):
            if path.stem == "_source_io":
                continue
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if not isinstance(node, ast.Call):
                    continue
                if isinstance(node.func, ast.Name) and node.func.id == "open":
                    violations.append((path.name,node.lineno))
                if not isinstance(node.func, ast.Attribute) or node.func.attr not in direct:
                    continue
                obj = ast.unparse(node.func.value)
                if obj in {"source_io", "archive", "zstd"}:
                    continue
                if path.stem == "registry" and obj == "destination":
                    continue
                violations.append((path.name,node.lineno,obj))
        self.assertFalse(violations)

    def test_shared_previews_and_unrelated_embedded_origins_are_ignored(self):
        from tests.test_claude_chat import cache, msg, ORG, SID
        other = self.home / ".config/Cue/IndexedDB/https_example.org_0.indexeddb.leveldb"
        write(other / "CURRENT")
        root = self.home / ".config/Claude/Cache/Cache_Data"
        cache(root/"sample_0", f"https://claude.ai/api/organizations/{ORG}/chat_conversations/{SID}",
              {"snapshot":{"conversation_uuid": SID, "chat_messages":[msg("u", "human", 1, "someone else")]}})
        with self.untouched(other/"CURRENT"):
            self.cli("--include-browser-data")
        report = json.loads((self.out/"coverage_report.json").read_bytes())
        self.assertEqual(report["claude_chat"]["shared_previews_excluded"], 1)
        self.assertFalse(prompt_markers(self.out))

    def test_omitted_system_roots_are_not_searched_for_programs(self):
        network = self.root / "OneDrive - Docs"
        binary = "fixture.exe" if os.name == "nt" else "fixture"
        write(network / binary)
        file = write(self.root / "bin" / binary)
        file.chmod(0o700)
        with patch.dict(os.environ, {"PATH":os.pathsep.join((str(network), str(file.parent)))}), \
                self.untouched(network):
            self.assertEqual(local.find_program("fixture"), str(file))

    def test_user_filtered_scope_reaches_both_sampling_paths(self):
        from semantic.pipeline import evaluate_snapshot
        from semantic.subagent_bridge import export_l2_shards
        from tests.test_resample_census import Fiction
        source = write(self.root/"individual.json", {"messages":[
            {"role":"user", "content":f"choice-1-{i}", "timestamp":f"2026-01-02T08:00:0{i}Z"}
            for i in range(4)]})
        self.cli("--sources-only", "--personal-export", source, metrics=True)
        snap, telemetry, _ = load_snapshot_sessions(self.out)
        self.assertEqual(len(snap), 1)
        self.assertIs(telemetry["limited_sources"], True)
        backend = Fiction()
        cli = evaluate_snapshot(self.out, self.root/"cli", backend, workers=1, batch_mode=False)
        bridge = export_l2_shards(self.out, self.root/"gui", judge_model=backend.model_id)
        self.assertIs(cli["score_report"]["sampling"]["filtered_run"], True)
        self.assertIs(bridge["sampling_meta"]["filtered_run"], True)

    def test_bounded_stream_declines_an_oversized_row_as_a_unit(self):
        scan = source_io.Scan()
        with source_io.scanning(scan), patch.object(source_io, "DOCUMENT_LIMIT", 6):
            rows = source_io.bounded_lines(io.BytesIO(b"a\n0123456\n"), "fixture")
            self.assertEqual(next(rows), b"a\n")
            with self.assertRaisesRegex(OSError, "decoded_size_limit"):
                next(rows)
        self.assertEqual(scan.skipped["decoded_size_limit"], 1)

    @unittest.skipUnless(sys.platform == "darwin", "Apple filesystem policy")
    def test_macos_process_declines_dataless_retrieval_and_automounts(self):
        import ctypes
        local.checked(self.home)
        system = ctypes.CDLL(None)
        self.assertEqual(system.getiopolicy_np(3, 0), 1)
        self.assertEqual(system.getiopolicy_np(5, 0), 1)

    def test_unsafe_model_catalog_is_ignored(self):
        from semantic.model_router import _discover_codex_candidates
        target = write(self.root/"other/models_cache.json", [])
        self.link(self.home/".codex/models_cache.json", target)
        with self.untouched(target):
            self.assertEqual(_discover_codex_candidates("l2", "balanced", {}), [])

    def test_model_cache_output_is_blocked_before_sqlite_creation(self):
        dest = self.home / ".codex/canary.sqlite"
        with self.assertRaisesRegex(ValueError, "client_storage"):
            SemanticCache(dest)
        self.assertFalse(dest.exists())

    def test_manually_excluded_root_skips_input_and_output(self):
        private = self.root / "custom-root"
        write(private / "logs/stats.json")
        with patch.dict(os.environ, {"ELSE_BENCH_EXCLUDE":str(private)}), self.untouched(private):
            with self.assertRaisesRegex(ValueError, "excluded_root"):
                local.artifact(private / "report.html")
            self.assertFalse(source_io.is_file(private / "logs/stats.json"))


if __name__ == "__main__":
    unittest.main()
