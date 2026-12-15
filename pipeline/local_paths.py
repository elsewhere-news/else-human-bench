"""Shared pre-I/O checks for client stores, snapshots, caches and report paths."""
from __future__ import annotations

from contextlib import contextmanager
import os
from pathlib import Path
import re
import stat
import sys
import unicodedata

from . import local_volumes

_SYNC_FOLDER = re.compile(
    r"^(?:\.?(?:onedrive|dropbox|icloud(?: drive)?|google ?drive|my drive|sharepoint|"
    r"wps ?(?:cloud(?: files)?|drive|云盘|网盘|云文档)|百度网盘(?:同步空间)?|baidu(?:netdisk|syncdisk)|"
    r"坚果云|nutstore|阿里云盘|夸克网盘|腾讯微云|微云同步盘|企业网盘|企业云盘|"
    r"synologydrive|synology drive|box sync|box drive|nextcloud|owncloud|pcloud drive|megasync|"
    r"cloudstorage|mobile documents|filestream|drivefs|cloudfiles|fileprovider))"
    r"(?:$|[ _.(\-–—])", re.I)
_SYNC_ENV = ("OneDrive", "OneDriveConsumer", "OneDriveCommercial", "Dropbox", "GoogleDrive")
_SYSTEM_ALIASES = {"/tmp": "/private/tmp", "/var": "/private/var"}


class BlockedPath(OSError):
    """A safe-to-display reason, never the potentially sensitive filesystem path."""

    def __init__(self, reason, component=None):
        self.reason = reason
        self.component = component
        super().__init__(f"Local file policy: {reason}")


def absolute(value):
    """Lexical only. Do not use resolve, realpath, expandvars or filesystem lookups."""
    raw = os.fspath(value)
    if raw.startswith(("//", "\\\\")) or "\x00" in raw:
        raise BlockedPath("network_or_device")
    if raw == "~" or raw.startswith(("~/", "~\\")):
        raw = str(Path.home() / raw[2:])
    elif raw.startswith("~"):
        raise BlockedPath("ambiguous_path")
    path = Path(raw)
    if ".." in path.parts:
        raise BlockedPath("parent_traversal")
    if os.name == "nt":
        if (path.drive or path.root) and not path.is_absolute():
            raise BlockedPath("ambiguous_path")
    if not path.is_absolute():
        path = Path.cwd() / path
    if os.name == "nt":
        if not re.fullmatch("[a-zA-Z]:", path.drive):
            raise BlockedPath("network_or_device")
        for part in path.parts[1:]:
            if any(ch in part for ch in ':*?"<>|') or part.endswith((" ", ".")) or re.fullmatch(
                    r"(?:CON|PRN|AUX|NUL|COM[0-9]|LPT[0-9])(?:\..*)?", part, re.I):
                raise BlockedPath("ambiguous_path")
    elif sys.platform == "darwin" and len(path.parts) > 1:
        alias = _SYSTEM_ALIASES.get("/" + path.parts[1])
        if alias:
            path = Path(alias, *path.parts[2:])
    return path


def sync_name(name):
    name = unicodedata.normalize("NFKC", name).casefold()
    return bool(_SYNC_FOLDER.match(name) or name.endswith(".icloud"))


def _under(path, parent):
    if sys.platform == "darwin":
        return (str(path).casefold() + "/").startswith(str(parent).casefold().rstrip("/") + "/")
    return path.is_relative_to(parent)


def _precheck(path, *, output=False):
    for piece in path.parts[1:]:
        if sync_name(piece):
            raise BlockedPath("sync_folder", piece)
    for key in _SYNC_ENV:
        base = os.environ.get(key)
        if base and Path(base).is_absolute() and _under(path, absolute(base)):
            raise BlockedPath("sync_folder", key)
    for value in os.environ.get("ELSE_BENCH_EXCLUDE", "").split(os.pathsep):
        if value and _under(path, absolute(value)):
            raise BlockedPath("excluded_root", value)
    if output:
        home = absolute(Path.home())
        if any(_under(path, home / folder) for folder in ("Desktop", "Documents", "Downloads")):
            raise BlockedPath("redirectable_output")
        if any(_under(path, home / folder) for folder in (".codex", ".claude", ".kimi-code", ".openclaw",
                ".qclaw", ".dsh", ".gemini", ".copilot", ".qwen", ".qoder", ".workbuddy", ".qwenworkcn")):
            raise BlockedPath("client_storage")
    if local_volumes.blocked_volume(path):
        raise BlockedPath("remote_or_unknown_volume")


def attribute_reason(info):
    if stat.S_ISLNK(info.st_mode):
        return "link"
    if getattr(info, "st_flags", 0) & 0x40000000:  # SF_DATALESS
        return "dataless"
    if reason := local_volumes.windows_reason(getattr(info, "st_file_attributes", 0)):
        return reason
    if not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
        return "special_file"
    return None


def inspect(value, *, output=False, missing=False):
    """Inspect ancestors in order. Even stat of a child can recall its parent."""
    path = absolute(value)
    _precheck(path, output=output)
    current = actual = Path(path.anchor)
    info = None
    for part in path.parts[1:]:
        current = current / part
        try:
            if os.name == "nt":
                attributes, name = local_volumes.windows_attributes(current)
                reason = local_volumes.windows_reason(attributes)
                if reason:
                    raise BlockedPath(reason, current)
                # A DOS short name can otherwise disguise a sync folder or a
                # redirected Desktop. Check the long name returned by enumeration.
                actual = actual / name
                if actual != current:
                    _precheck(actual, output=output)
                if attributes & 0x10 and local_volumes.windows_sync_root(current):
                    raise BlockedPath("registered_sync_root", current)
                if current != path:
                    if not attributes & 0x10:
                        raise NotADirectoryError
                    continue
            info = os.lstat(current)
        except FileNotFoundError:
            if missing:
                return path, None
            raise
        if reason := attribute_reason(info):
            raise BlockedPath(reason, current)
        if current != path and not stat.S_ISDIR(info.st_mode):
            raise NotADirectoryError
    if info is None:
        raise BlockedPath("volume_root")
    if stat.S_ISREG(info.st_mode) and info.st_nlink > 1:
        raise BlockedPath("multiple_links", path)
    return path, info


def checked(value, *, output=False, missing=True):
    """Require a local path or fail the requested operation before any writes."""
    try:
        return inspect(value, output=output, missing=missing)[0]
    except OSError as exc:
        reason = getattr(exc, "reason", "inaccessible")
        raise ValueError(f"Choose a local, non-synced path without links ({reason}).") from None


def storage_root():
    home = Path.home()
    if os.name == "nt":
        base = home / "AppData/Local"
    elif sys.platform == "darwin":
        base = home / "Library/Application Support"
    else:
        base = home / ".local/state"
    return checked(base / "else-human-bench", output=True)


def store_path(path, *, output=False):
    """SQLite can look up journal siblings on its own, outside Python's open()."""
    path = checked(path, output=output)
    for suffix in ("-wal", "-shm", "-journal"):
        checked(str(path) + suffix, output=output)
    return path


def check_arguments(args):
    """Validate Path CLI arguments before resolving, opening, locking or creating."""
    for key, value in vars(args).items():
        if isinstance(value, Path):
            setattr(args, key, checked(value, output=True))


def _open_fd(path, flags):
    flags |= getattr(os, "O_NONBLOCK", 0)
    if os.name == "nt":
        return os.open(path, flags | os.O_BINARY)
    if hasattr(os, "O_NOFOLLOW_ANY"):
        return os.open(path, flags | os.O_NOFOLLOW_ANY)
    # POSIX fallback: pin ancestors using directory descriptors. O_NOFOLLOW
    # alone only checks the last component and would allow a replaced parent.
    parent_flags = getattr(os, "O_PATH", os.O_RDONLY) | os.O_DIRECTORY | os.O_NOFOLLOW
    parent = os.open(path.anchor, parent_flags)
    try:
        for part in path.parts[1:-1]:
            child = os.open(part, parent_flags, dir_fd=parent)
            os.close(parent)
            parent = child
        return os.open(path.name, flags | os.O_NOFOLLOW, dir_fd=parent)
    finally:
        os.close(parent)


def _verified_fd(path, info, flags):
    fd = _open_fd(path, flags)
    try:
        actual = os.fstat(fd)
        if (not os.path.samestat(info, actual) or attribute_reason(actual)
                or (stat.S_ISREG(actual.st_mode) and actual.st_nlink > 1)):
            raise BlockedPath("entry_changed")
        return fd
    except BaseException:
        os.close(fd)
        raise


def open_read(value, mode="r", *, encoding=None, limit=None):
    if mode not in {"rb", "r"}:
        raise ValueError("Read-only access required")
    path, info = inspect(value)
    if not stat.S_ISREG(info.st_mode):
        raise IsADirectoryError
    if limit is not None and info.st_size > limit:
        raise BlockedPath("size_limit")
    return os.fdopen(_verified_fd(path, info, os.O_RDONLY), mode, encoding=encoding)


@contextmanager
def entries(value):
    """Enumerate a verified directory. Consumers must check each child before use."""
    path, info = inspect(value)
    if not stat.S_ISDIR(info.st_mode):
        raise NotADirectoryError
    if os.name == "nt":
        with os.scandir(path) as it:
            yield it
        return
    fd = _verified_fd(path, info, os.O_RDONLY | os.O_DIRECTORY)
    try:
        with os.scandir(fd) as it:
            yield it
    finally:
        os.close(fd)


def artifact(value):
    return checked(value, output=True)


def temporary_root():
    # tempfile.gettempdir() may itself test-write a caller's redirected TMPDIR.
    folder = artifact(storage_root() / "tmp")
    folder.mkdir(parents=True, mode=0o700, exist_ok=True)
    return folder


def executable(value, *, remaining_links=12):
    """Local program search only. POSIX package managers often use symlinks."""
    try:
        path, info = inspect(value)
        if stat.S_ISREG(info.st_mode) and os.access(path, os.X_OK):
            return str(path)
    except BlockedPath as exc:
        if os.name == "posix" and exc.reason == "link" and remaining_links:
            link = exc.component
            try:
                target = link.parent / os.readlink(link)
                candidate = Path(os.path.normpath(target)) / absolute(value).relative_to(link)
                return executable(candidate, remaining_links=remaining_links - 1)
            except (OSError, ValueError):
                pass
    except OSError:
        pass
    return None


def find_program(name, *, fallback=()):
    """Avoid shutil.which probing a remote PATH entry or searching the working directory."""
    if not re.fullmatch(r"[a-zA-Z0-9_-]+", name):
        raise ValueError("Expected a local program name")
    suffixes = (".exe", ".cmd", ".bat", ".com") if os.name == "nt" else ("",)
    for directory in (*os.environ.get("PATH", "").split(os.pathsep), *fallback):
        if directory and Path(directory).is_absolute():
            for suffix in suffixes:
                if program := executable(Path(directory) / (name + suffix)):
                    return program
    return None
