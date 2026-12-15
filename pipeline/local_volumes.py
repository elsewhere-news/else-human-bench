"""Check mounted filesystems without walking into them or changing desktop settings."""
from __future__ import annotations

import ctypes
import os
import re
import sys
import threading
import time
from functools import lru_cache
from pathlib import Path

# Restrict automatic reads to recognizable local filesystems. An unknown
# userspace driver may implement a cloud or remote volume even on a fixed disk.
_LINUX_LOCAL = frozenset("ext2 ext3 ext4 xfs btrfs f2fs tmpfs ramfs overlay zfs jfs reiserfs bcachefs "
                         "vfat exfat ntfs ntfs3 hfsplus squashfs erofs rootfs".split())
_MAC_LOCAL = frozenset({"apfs", "hfs", "msdos", "exfat", "ntfs", "tmpfs"})

# File Attribute Constants, winnt.h. RECALL_ON_OPEN is an enumeration attribute.
_WINDOWS_FLAGS = {
    0x1000: "offline", 0x40000: "recall_on_open",
    0x400000: "recall_on_access", 0x400: "reparse_point",
}


def windows_reason(attributes):
    return next((name for bit, name in _WINDOWS_FLAGS.items() if attributes & bit), None)


def linux_mounts(lines):
    """Parse /proc/self/mountinfo, including escaped paths and bind mounts."""
    roots = set()
    seen_root = False
    for line in lines:
        left, right = line.split(" - ", 1)
        fields = left.split()
        fstype = right.split()[0]
        mount = re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), fields[4])
        if mount == "/":
            seen_root = True
        if fstype not in _LINUX_LOCAL or (fields[3] != "/" and mount != "/" and fstype != "btrfs"):
            roots.add(mount)
    if not seen_root:
        raise OSError("Missing root mount")
    return roots


class _DarwinStatfs(ctypes.Structure):
    # __DARWIN_STRUCT_STATFS64, sys/mount.h. getfsstat64 copies into our buffer.
    _fields_ = [
        ("sizes", ctypes.c_uint32 * 2), ("counts", ctypes.c_uint64 * 5),
        ("fsid", ctypes.c_int32 * 2), ("owner", ctypes.c_uint32), ("type", ctypes.c_uint32),
        ("flags", ctypes.c_uint32), ("subtype", ctypes.c_uint32), ("fstype", ctypes.c_char * 16),
        ("mount", ctypes.c_char * 1024), ("source", ctypes.c_char * 1024),
        ("extended", ctypes.c_uint32 * 8),
    ]


def _darwin_mounts():
    # MNT_NOWAIT only asks the kernel for cached mount data, never statfs(path).
    getfsstat = ctypes.CDLL(None, use_errno=True).getfsstat64
    getfsstat.argtypes = [ctypes.POINTER(_DarwinStatfs), ctypes.c_int, ctypes.c_int]
    count = getfsstat(None, 0, 2)
    if count < 1 or count > 100_000:
        raise OSError("Cannot enumerate mounts")
    entries = (_DarwinStatfs * (count + 16))()
    used = getfsstat(entries, ctypes.sizeof(entries), 2)
    if not 0 < used < len(entries) or not any(row.mount == b"/" for row in entries[:used]):
        raise OSError("Incomplete mount list")
    return {os.fsdecode(row.mount) for row in entries[:used]
            if not row.flags & 0x1000 or row.flags & 0x00400000
            or os.fsdecode(row.fstype) not in _MAC_LOCAL}


@lru_cache(maxsize=1)
def _process_policy():
    # These switches apply only to this Python process, never to a cloud client
    # or system preference. Set them before inspecting even parent directories.
    if sys.platform == "darwin":
        libc = ctypes.CDLL(None, use_errno=True)
        # sys/resource.h: materialize dataless files OFF, resolve automount triggers OFF.
        for kind in (3, 5):
            if libc.setiopolicy_np(kind, 0, 1) or libc.getiopolicy_np(kind, 0) != 1:
                raise OSError("Cannot disable automatic file retrieval")
    elif os.name == "nt":
        # Windows can hide cloud reparse attributes from legacy applications.
        mode = ctypes.WinDLL("ntdll").RtlSetProcessPlaceholderCompatibilityMode
        mode.argtypes = [ctypes.c_byte]
        mode.restype = ctypes.c_byte
        if mode(2) < 0:  # PHCM_EXPOSE_PLACEHOLDERS
            raise OSError("Cannot inspect cloud placeholders")


def windows_drive_is_local(drive):
    from ctypes import wintypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    target = ctypes.create_unicode_buffer(32768)
    query = kernel.QueryDosDeviceW
    query.argtypes = (wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD)
    query.restype = wintypes.DWORD
    if not query(drive, target, len(target)):
        return False
    # An SMB mapping, SUBST alias or virtual drive can present like C:\.
    if not re.fullmatch(r"\\Device\\HarddiskVolume[0-9]+", target.value, re.I):
        return False
    return kernel.GetDriveTypeW(ctypes.c_wchar_p(drive + "\\")) == 3  # DRIVE_FIXED


@lru_cache(maxsize=1)
def _find_functions():
    from ctypes import wintypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    find = kernel.FindFirstFileW
    find.argtypes = (wintypes.LPCWSTR, ctypes.POINTER(wintypes.WIN32_FIND_DATAW))
    find.restype = wintypes.HANDLE
    close = kernel.FindClose
    close.argtypes = (wintypes.HANDLE,)
    return find, close


def windows_attributes(path):
    """Query the exact entry in its checked parent, without opening the target."""
    from ctypes import wintypes
    find, close = _find_functions()
    data = wintypes.WIN32_FIND_DATAW()
    handle = find(os.fspath(path), ctypes.byref(data))
    if handle == wintypes.HANDLE(-1).value:
        code = ctypes.get_last_error()
        if code in (2, 3):
            raise FileNotFoundError
        raise OSError("Cannot inspect file attributes")
    close(handle)
    return data.dwFileAttributes, data.cFileName


@lru_cache(maxsize=1)
def _sync_root_query():
    from ctypes import wintypes
    try:
        query = ctypes.WinDLL("cldapi").CfGetSyncRootInfoByPath
    except (OSError, AttributeError):
        return None
    query.argtypes = (wintypes.LPCWSTR, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
                      ctypes.POINTER(wintypes.DWORD))
    query.restype = ctypes.c_long
    return query


@lru_cache(maxsize=8192)
def _registered_directory(path, interval):
    # Additional coverage for pinned or otherwise ordinary entries underneath
    # a registered Windows Cloud Files sync root with a user-defined name.
    query = _sync_root_query()
    if query is None:
        return False
    root_id = ctypes.c_int64()
    length = ctypes.c_ulong()
    return query(os.fspath(path), 0, ctypes.byref(root_id), ctypes.sizeof(root_id), ctypes.byref(length)) == 0


def windows_sync_root(path):
    return _registered_directory(path, int(time.monotonic()))


_lock = threading.Lock()
_next_refresh = 0.0
_mounts = frozenset()
_drives = {}


def blocked_volume(path: Path) -> bool:
    """Reject uncertain volumes before even lstat. Refresh during long scans."""
    global _next_refresh, _mounts
    try:
        _process_policy()
        with _lock:
            now = time.monotonic()
            if now >= _next_refresh:
                if sys.platform == "darwin":
                    roots = _darwin_mounts()
                elif sys.platform.startswith("linux"):
                    with open("/proc/self/mountinfo", "rb") as stream:
                        roots = linux_mounts(os.fsdecode(line) for line in stream)
                elif os.name == "nt":
                    roots = set()
                    _drives.clear()
                else:
                    return True
                _mounts = frozenset(Path(name) for name in roots)
                _next_refresh = now + 1
            if os.name == "nt":
                drive = path.drive.upper()
                if drive not in _drives:
                    _drives[drive] = windows_drive_is_local(drive)
                return not _drives[drive]
            if sys.platform == "darwin":
                # Most APFS installations are case insensitive.
                return any(path.is_relative_to(p) for p in _mounts) or any(
                    str(path).casefold().startswith(str(p).casefold().rstrip("/") + "/")
                    or str(path).casefold() == str(p).casefold() for p in _mounts)
            return path in _mounts or any(parent in _mounts for parent in path.parents)
    except (AttributeError, OSError, ValueError, IndexError, ImportError):
        return True
