"""The only filesystem interface for source adapters. All access is read-only."""
from __future__ import annotations

from collections import Counter
from contextlib import contextmanager
from contextvars import ContextVar
from fnmatch import fnmatchcase
import os
from pathlib import Path
import re
import stat

from pipeline import local_paths as local

MIB = 1024**2
DOCUMENT_LIMIT = 128 * MIB
STREAM_LIMIT = 2 * 1024 * MIB
WAL_COPY_LIMIT = 256 * MIB
ARCHIVE_LIMIT = 256 * MIB
MAX_DEPTH = 40

# Do not let a weaker decoder recover a file declined by a native adapter.
_DELETED = re.compile(r"(?:^|[._-])deleted(?:[._-]|$)", re.I)
_BACKUP = re.compile(r"\.(?:bak|backup|reset)(?:\.|$)", re.I)
_TRASH = {".trash", ".trash-1000", "$recycle.bin", ".trashes", "recycler", "trash", "recycle.bin"}
_CURRENT = ContextVar("source_scan", default=None)
_BOUND = ContextVar("source_limit", default=None)


class Scan:
    def __init__(self, *, exclude=(), personal=(), browser=False):
        self.exclude = tuple(local.absolute(p) for p in exclude)
        self.personal = {local.absolute(p) for p in personal}
        self.browser = browser
        self.skipped = Counter()
        self._seen = set()

    def skip(self, reason, path):
        key = (reason, path)
        if key not in self._seen:
            self.skipped[reason] += 1
            self._seen.add(key)


@contextmanager
def scanning(scan):
    token = _CURRENT.set(scan)
    try:
        yield
    finally:
        _CURRENT.reset(token)


@contextmanager
def confined(root, *, single=False):
    """In particular, an explicit file must never expand into its parent store."""
    token = _BOUND.set((local.absolute(root), single))
    try:
        yield
    finally:
        _BOUND.reset(token)


def skip(reason, path):
    scan = _CURRENT.get()
    if scan is not None:
        scan.skip(reason, path)


def browser_enabled():
    scan = _CURRENT.get()
    return scan is not None and scan.browser


def _check(path):
    path = local.absolute(path)
    scope = _BOUND.get()
    if scope:
        root, single = scope
        if not (path == root or (not single and path.is_relative_to(root))):
            raise local.BlockedPath("outside_selection", path)
    scan = _CURRENT.get()
    if scan:
        for excluded in scan.exclude:
            if local._under(path, excluded):
                raise local.BlockedPath("excluded_root", excluded)
    if any(p.casefold() in _TRASH or p.casefold().startswith(".trash-") for p in path.parts):
        raise local.BlockedPath("trash", path)
    if _DELETED.search(path.name) or any(p.casefold() in (".deleted", "deleted") for p in path.parts[1:-1]):
        raise local.BlockedPath("deleted", path)
    if _BACKUP.search(path.name) and not (scan and path in scan.personal):
        raise local.BlockedPath("backup_or_reset", path)
    return path


def _record(path, exc):
    if not isinstance(exc, (FileNotFoundError, NotADirectoryError)):
        skip(getattr(exc, "reason", "inaccessible"), getattr(exc, "component", None) or path)


def _info(path):
    try:
        return local.inspect(_check(path))[1]
    except OSError as exc:
        _record(path, exc)
        raise


def is_dir(path):
    try:
        return stat.S_ISDIR(_info(path).st_mode)
    except OSError:
        return False


def is_file(path):
    try:
        return stat.S_ISREG(_info(path).st_mode)
    except OSError:
        return False


def names(folder, *, strict=False):
    """Yield names only. No DirEntry.is_dir() or implicit target lookup."""
    try:
        with local.entries(_check(folder)) as it:
            yield from (entry.name for entry in it)
    except OSError as exc:
        _record(folder, exc)
        if strict:
            raise


def children(folder, pattern="*"):
    for name in names(folder):
        if not fnmatchcase(os.path.normcase(name), os.path.normcase(pattern)):
            continue
        path = folder / name
        try:
            info = _info(path)
        except OSError:
            continue
        yield path, stat.S_ISDIR(info.st_mode)


def glob(root, pattern):
    """A deliberately small set of patterns used by the journal adapters."""
    parts = pattern.split("/")
    if not all(part and part not in (".", "..") and "\\" not in part and ":" not in part for part in parts):
        return

    def visit(folder, pos, depth):
        if depth > MAX_DEPTH:
            skip("depth_limit", folder)
            return
        part = parts[pos]
        if part == "**":
            if pos + 1 < len(parts):
                yield from visit(folder, pos + 1, depth)
            for child, directory in children(folder):
                if directory:
                    yield from visit(child, pos, depth + 1)
        elif not any(c in part for c in "*?["):
            child = folder / part
            if pos + 1 < len(parts):
                yield from visit(child, pos + 1, depth + 1)
            elif is_file(child) or is_dir(child):
                yield child
        else:
            for child, directory in children(folder, part):
                if pos + 1 == len(parts):
                    yield child
                elif directory:
                    yield from visit(child, pos + 1, depth + 1)

    yield from visit(root, 0, 0)


def open_file(path, mode="r", *, encoding=None, limit=STREAM_LIMIT):
    try:
        return local.open_read(_check(path), mode, encoding=encoding, limit=limit)
    except OSError as exc:
        _record(path, exc)
        raise


def read_bytes(path):
    with open_file(path, "rb", limit=DOCUMENT_LIMIT) as stream:
        data = stream.read(min(os.fstat(stream.fileno()).st_size, DOCUMENT_LIMIT) + 1)
        if len(data) > DOCUMENT_LIMIT:
            skip("size_limit", path)
            raise local.BlockedPath("size_limit")
        return data


def read_text(path, encoding="utf-8"):
    return read_bytes(path).decode(encoding)


def file_stat(path):
    info = _info(path)
    if not stat.S_ISREG(info.st_mode):
        raise IsADirectoryError
    return info


def database(path, *, immutable=False):
    """Validate before handing a filename to SQLite's native VFS."""
    path = _check(path)
    size = file_stat(path).st_size
    main_size = size
    if not immutable:
        for suffix in ("-wal", "-shm", "-journal"):
            sibling = Path(str(path) + suffix)
            try:
                # A single-file import never reads siblings, even if available.
                length = file_stat(sibling).st_size
                if suffix == "-wal" and length and main_size + length > WAL_COPY_LIMIT:
                    skip("wal_copy_limit", path)
                    raise local.BlockedPath("wal_copy_limit")
                size += length
            except FileNotFoundError:
                continue
    if size > STREAM_LIMIT:
        skip("size_limit", path)
        raise local.BlockedPath("size_limit")
    return path


def single_file():
    return bool(_BOUND.get() and _BOUND.get()[1])


def bounded_lines(stream, source, *, limit=None):
    """Bound expansion before allocating an entire malicious or corrupt record."""
    remaining = STREAM_LIMIT if limit is None else limit
    while True:
        line = stream.readline(min(remaining, DOCUMENT_LIMIT) + 1)
        if not line:
            return
        if len(line) > remaining or len(line) > DOCUMENT_LIMIT:
            skip("decoded_size_limit", source)
            raise local.BlockedPath("decoded_size_limit")
        remaining -= len(line)
        yield line
