#!/usr/bin/env python3
"""Read an L1 snapshot locally and print only aggregate credential-rule matches."""
from __future__ import annotations

from collections import Counter
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import sys
import zlib

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from pipeline import local_paths as local
from pipeline.cli_diagnostics import RedactingArgumentParser
from pipeline.evidence_store import FILENAME
from pipeline.redaction import redact_data, redact_text


def _scan_evidence(path: Path, counts: Counter) -> None:
    # Never open the live clients or attach a writable SQLite database. Published
    # L1 evidence stores are immutable; don't silently ignore an uncheckpointed WAL.
    path = local.store_path(path)
    wal = Path(str(path) + "-wal")
    if wal.exists() and wal.stat().st_size:
        raise ValueError("Uncheckpointed evidence store")
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        for digest, size, compressed in db.execute("SELECT sha256, bytes, compressed FROM payloads"):
            raw = zlib.decompress(compressed)
            if len(raw) != size or hashlib.sha256(raw).hexdigest() != digest:
                raise ValueError("Invalid evidence payload")
            redact_data(json.loads(raw), counts)


def audit_snapshot(folder: Path) -> dict[str, int]:
    """Count stored occurrences (including repeated text), never distinct secret values."""
    folder = local.checked(folder, missing=False)
    counts = Counter()
    allowed = {"canonical_sessions.jsonl", "unattributed_sessions.jsonl", "unplaced_sessions.jsonl",
               "raw_telemetry.json", "card_summary.json", "l1_audit.json", "coverage_report.json",
               "validation.json", "pricing_catalog.json", "reconciliation.md", "source_coverage.md",
               FILENAME, "evidence_store.sqlite"}
    header = local.checked(folder / "manifest.json")
    if header.is_file():
        with local.open_read(header, "rb", limit=1024**2) as stream:
            manifest = json.load(stream)
        if not isinstance(manifest, dict) or not isinstance(manifest.get("files"), dict):
            raise ValueError("Invalid snapshot file list")
        redact_data(manifest, counts)
        allowed.intersection_update(manifest["files"])
    if "canonical_sessions.jsonl" not in allowed:
        raise ValueError("Missing canonical snapshot")
    for name in sorted(allowed):
        path = local.checked(folder / name)
        if not path.is_file():
            if name == "canonical_sessions.jsonl" or header.is_file():
                raise ValueError("Incomplete snapshot")
            continue
        if path.name in {FILENAME, "evidence_store.sqlite"}:
            _scan_evidence(path, counts)
        elif path.suffix == ".jsonl":
            with local.open_read(path, "rb") as stream:
                for line in stream:
                    if line.strip():
                        redact_data(json.loads(line), counts)
        elif path.suffix == ".json":
            with local.open_read(path, "rb") as stream:
                redact_data(json.load(stream), counts)
        elif path.suffix in {".md", ".log", ".txt"}:
            with local.open_read(path, encoding="utf-8") as stream:
                redact_text(stream.read(), counts)
    return dict(sorted(counts.items()))


def main(argv=None) -> int:
    parser = RedactingArgumentParser(description=__doc__)
    parser.add_argument("snapshot", type=Path)
    args = parser.parse_args(argv)
    try:
        counts = audit_snapshot(args.snapshot)
    except (OSError, ValueError, TypeError, RecursionError, sqlite3.Error, zlib.error):
        # Never echo a source field, raw path, exception excerpt, or partial counts.
        print("Snapshot audit incomplete: unreadable or invalid snapshot.", file=sys.stderr)
        return 1
    print(json.dumps(counts, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
