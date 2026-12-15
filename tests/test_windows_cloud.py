"""Windows Cloud Files integration on disposable hosted workers only.

Register a fresh, empty temporary folder with a fictional name. No account,
network service, existing sync root, driver configuration or payload is used.
"""
import ctypes as c
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from parsers.registry import collect
from pipeline import local_paths as local, local_volumes


@unittest.skipUnless(os.name == "nt" and os.environ.get("GITHUB_ACTIONS") == "true"
                     and os.environ.get("RUNNER_ENVIRONMENT") == "github-hosted",
                     "Requires a disposable Windows cloud-files worker")
class CloudFiles(unittest.TestCase):
    def test_custom_sync_root_and_real_unhydrated_placeholder(self):
        # cfapi.h (64-bit Windows). The provider never connects to a server.
        class Registration(c.Structure):
            _fields_ = [("size", c.c_uint32), ("name", c.c_wchar_p), ("version", c.c_wchar_p),
                        ("identity", c.c_void_p), ("length", c.c_uint32),
                        ("file_id", c.c_void_p), ("file_length", c.c_uint32), ("provider", c.c_ubyte * 16)]

        class Policies(c.Structure):
            _fields_ = [("size", c.c_uint32), ("hydration", c.c_uint16), ("hydration_flags", c.c_uint16),
                        ("population", c.c_uint16), ("population_flags", c.c_uint16),
                        ("in_sync", c.c_uint32), ("hard_links", c.c_uint32), ("management", c.c_uint32)]

        class Metadata(c.Structure):
            _fields_ = [("times", c.c_int64 * 4), ("attributes", c.c_uint32), ("size", c.c_int64)]

        class Placeholder(c.Structure):
            _fields_ = [("name", c.c_wchar_p), ("metadata", Metadata), ("identity", c.c_void_p),
                        ("length", c.c_uint32), ("flags", c.c_uint32), ("result", c.c_long),
                        ("usn", c.c_int64)]

        api = c.WinDLL("cldapi")
        registration = Registration(size=c.sizeof(Registration), name="Synthetic Bench Fixture", version="1")
        policies = Policies(size=c.sizeof(Policies), hydration=2, population=3)
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            root = home / ".claude" / "projects" / "ordinary-name"
            root.mkdir(parents=True)
            folder = c.c_wchar_p(str(root))
            hr = api.CfRegisterSyncRoot(folder, c.byref(registration), c.byref(policies), 0)
            self.assertEqual(hr, 0, f"Register fixture: {hr:#x}")
            try:
                self.assertTrue(local_volumes.windows_sync_root(root))
                with self.assertRaises(ValueError):
                    local.artifact(root / "future-output")
                identity = c.create_string_buffer(b"fixture")
                entry = Placeholder(name="example.jsonl", identity=c.addressof(identity), length=7)
                entry.metadata.attributes = 0x80
                entry.metadata.size = 4096
                done = c.c_uint32()
                hr = api.CfCreatePlaceholders(folder, c.byref(entry), 1, 0, c.byref(done))
                self.assertEqual(hr, 0, f"Create fixture: {hr:#x}, entry: {entry.result:#x}")
                self.assertEqual(done.value, 1)
                path = root / entry.name
                before = local_volumes.windows_attributes(path)[0]
                self.assertTrue(local_volumes.windows_reason(before))
                with patch.object(local, "open_read", side_effect=AssertionError("unexpected file open")):
                    rows, report = collect(home, [], home / "out")
                self.assertFalse(rows)
                self.assertTrue(report["discovery"]["safety_skips"])
                self.assertEqual(local_volumes.windows_attributes(path)[0], before)
                path.unlink()
            finally:
                self.assertEqual(api.CfUnregisterSyncRoot(folder), 0)
