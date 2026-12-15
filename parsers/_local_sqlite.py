"""Read a stable local database and WAL without writing client data to files."""
from . import _source_io as source_io
from contextlib import closing, contextmanager
import os
from pathlib import Path
import sqlite3
import time


def _identity(path):
    try:
        stat = source_io.file_stat(path)
    except FileNotFoundError:
        return None
    return stat.st_ino, stat.st_size, stat.st_mtime_ns


def _abort_busy(status, remaining, total):
    # sqlite3.Connection.backup retries SQLITE_BUSY indefinitely by default.
    if status in (5, 6):  # SQLITE_BUSY, SQLITE_LOCKED, including Python 3.10
        raise sqlite3.OperationalError("Source database busy during read-only backup")


@contextmanager
def read_database(path, audit):
    isolated = source_io.single_file()
    path = source_io.database(path, immutable=isolated)
    wal = Path(str(path) + "-wal")
    wal_state = None if isolated else _identity(wal)
    if isolated:
        audit["isolated_main_db_only"] = audit.get("isolated_main_db_only", 0) + 1
    has_wal = bool(wal_state and wal_state[1])
    uri = ":memory:" if has_wal else path.as_uri() + "?mode=ro&immutable=1"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        if has_wal:
            # In WAL mode an ordinary read-only connection can update the client's
            # shared-memory read marks. The no-lock VFS plus exclusive locking mode
            # gives SQLite a private in-process WAL index. Because cooperating
            # writers do not see this reader, verify stability across each backup.
            vfs = "win32-none" if os.name == "nt" else "unix-none"
            uri = path.as_uri() + "?mode=ro&vfs=" + vfs
            deadline = time.monotonic() + 30
            for _ in range(3):
                source_io.database(path)
                before = _identity(path), _identity(wal)
                try:
                    with closing(sqlite3.connect(uri, uri=True, timeout=0)) as src:
                        src.execute("PRAGMA locking_mode=EXCLUSIVE")
                        src.execute("PRAGMA query_only=ON")
                        src.execute("PRAGMA trusted_schema=OFF")
                        page_size = src.execute("PRAGMA page_size").fetchone()[0]
                        def guard(status, remaining, total):
                            _abort_busy(status, remaining, total)
                            if total * page_size > source_io.WAL_COPY_LIMIT or time.monotonic() > deadline:
                                source_io.skip("wal_copy_limit", path)
                                raise OSError("Read-only snapshot budget exceeded")
                        src.backup(db, pages=128, progress=guard, sleep=0)
                except sqlite3.Error:
                    if before == (_identity(path), _identity(wal)):
                        raise
                    continue
                if before == (_identity(path), _identity(wal)):
                    break
            else:
                raise OSError("Database changed while snapshotting its WAL")
            audit["wal_snapshots"] = audit.get("wal_snapshots", 0) + 1
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA temp_store=MEMORY")
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        yield db
