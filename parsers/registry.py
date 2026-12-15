"""Compose native stores, file-format discovery and explicit user-supplied locations."""
import importlib
import os
import pkgutil
import sqlite3
import zipfile
from collections import Counter
from pathlib import Path

import parsers
from pipeline import local_paths as local
from pipeline.snapshot_policy import POLICY
from . import _discovery, claude_code, codex
from . import _source_io as source_io

CORE = {"codex":".codex","claude_code":".claude","kimi_code":".kimi-code"}


def native_roots(home):
    return {home / name for name in (*CORE.values(), ".qclaw", ".openclaw", ".deepseek", ".dsh", ".gemini",
                                      ".copilot", ".qwen", ".qoder", ".workbuddy", ".workbuddy-ai", ".qwenworkcn", ".hermes", ".local/share/opencode",
                                      "Library/Application Support/QwenWorkCN",
                                      "Library/Application Support/Claude", "Library/Application Support/Claude-3p")}


def plugins():
    for item in sorted(pkgutil.iter_modules(parsers.__path__), key=lambda m:m.name):
        if not item.name.startswith("_") and item.name not in {"registry","common"}:
            module=importlib.import_module("parsers."+item.name)
            if (callable(getattr(module,"parse",None)) or
                (callable(getattr(module,"matches_discovered",None)) and callable(getattr(module,"read_discovered",None)))):
                yield item.name,module


def check_output(destination, roots):
    # Resolving every possible source used to follow links even for --home copies.
    dest = local.checked(destination, output=True)
    if any(local._under(dest, local.absolute(root)) for root in roots):
        raise ValueError("Choose an output directory outside the client data directories")


def collect(home, extras, destination, *, env_roots=(), exclude=(), personal=(),
            sources_only=False, include_browser=False):
    scan = source_io.Scan(exclude=exclude, personal=personal, browser=include_browser)
    with source_io.scanning(scan):
        data, coverage = _collect(home, extras, destination, list(env_roots), scan, sources_only)
    coverage["discovery"].update(
        policy=POLICY, sources_only=sources_only, browser_data=include_browser,
        limited_sources=bool(sources_only or scan.exclude or os.environ.get("ELSE_BENCH_EXCLUDE")),
        safety_skips=dict(sorted(scan.skipped.items())), confirmed_exports=len(scan.personal))
    return data, coverage


def _unverified(records):
    for record in records:
        if not record.get("ownership_status") or record.get("ownership_status") == "local_native":
            record.update(ownership_status="unverified", ownership_reason="import_owner_not_established")
    return records


def _collect(home, extras, destination, env_roots, scan, sources_only):
    extras = sorted(set(extras) | scan.personal)
    guarded = native_roots(home)
    check_output(destination, guarded)
    if destination.exists():
        if not destination.is_dir():
            raise ValueError("Output must be a directory")
        with local.entries(destination) as entries:
            contents = {entry.name for entry in entries}
        if contents and not _discovery.managed_output(destination, contents):
            raise ValueError("Use an empty directory or a prior else human bench output for results")
    data, coverage = [], {}
    sources = list(plugins())
    directories = {p for p in extras if source_io.is_dir(p)}
    guarded.update(directories)
    regular_export_dirs = {home, home/"Desktop", home/"Documents", home/"Downloads"}
    for p in extras:
        if p not in directories and p.parent not in regular_export_dirs and (
                p.suffix.lower() in _discovery.DB_SUFFIXES or p.parent.name.casefold() in _discovery.SESSION_DIRS):
            guarded.add(p.parent)
    check_output(destination, guarded)
    covered = set()
    for name, plug in sources:
        audit = {}
        if callable(getattr(plug, "parse", None)):
            try:
                if not sources_only and (name != "claude_chat" or scan.browser):
                    data.extend(plug.parse(home, audit))
                if callable(getattr(plug, "parse_additional", None)):
                    for directory in sorted(directories):
                        with source_io.confined(directory):
                            data.extend(_unverified(list(plug.parse_additional([directory], audit))))
            except (OSError, sqlite3.Error) as exc:
                audit["native_read_failure"] = type(exc).__name__
        guarded.update(Path(p) for p in audit.get("protected_roots", []))
        covered.update(Path(p) for p in audit.get("claimed_paths", []))
        coverage[name] = audit
    if not sources_only and home == Path.home():
        for name, key, parser in (("codex", "CODEX_HOME", codex), ("claude_code", "CLAUDE_CONFIG_DIR", claude_code)):
            value = os.environ.get(key)
            if not value or not Path(value).is_absolute():
                continue
            root = Path(value)
            if root == home / CORE[name] or not source_io.is_dir(root):
                continue
            guarded.add(root)
            detail = coverage[name]["configured_store"] = {}
            try:
                with source_io.confined(root):
                    data.extend(parser.parse_root(root, detail))
            except (OSError, sqlite3.Error) as exc:
                detail["native_read_failure"] = type(exc).__name__
        for key in ("XDG_DATA_HOME", "XDG_STATE_HOME"):
            value = os.environ.get(key)
            if value and Path(value).is_absolute():
                env_roots.append(Path(value))
    for p in covered:
        if p.parent not in regular_export_dirs:
            guarded.add(p.parent)
    audit = coverage["discovery"] = {"recognized": [], "unresolved": [], "decoder_counters": {}}
    paths, roots = _discovery.candidates(home, extras, covered, destination, audit, env_roots=env_roots,
                                         native=guarded - directories, sources_only=sources_only)
    app_stores = {Path(p) for p in audit["local_application_stores"]}
    for root in app_stores:
        guarded.add(root.parent if root.suffix.lower() in _discovery.DB_SUFFIXES else root)
    indexed_roots = [p for p in sorted(directories) if p.name.endswith(".leveldb") and source_io.is_file(p/"CURRENT")]
    if indexed_roots:
        from .desktop_sources import parse_indexed
        detail = {}
        for root in indexed_roots:
            with source_io.confined(root):
                data.extend(_unverified(list(parse_indexed([root], detail))))
        covered.update(Path(p) for p in detail.get("claimed_paths", []))
        audit["explicit_indexed_stores"] = detail
    for root in roots:
        detail = {}
        with source_io.confined(root):
            data.extend(_unverified(list(codex.parse_root(root, detail))))
        guarded.add(root)
        audit["recognized"].append({"path": str(root), "format": "embedded_codex", "details": detail})
    # A location choice alone is not evidence that the caller wrote every turn.
    nprobe = 0
    for path in paths:
        if path in covered:
            continue
        direct = path in extras
        app = next((p for p in app_stores if path.is_relative_to(p)), None)
        parent = next((p for p in path.parents if p in directories), None)
        try:
            scope = app.parent if app == path else app or parent or path
            with source_io.confined(path if direct else scope, single=direct):
                with source_io.open_file(path, "rb") as stream:
                    head = stream.read(16384)
                nprobe += 1
                format_name, records = _discovery.decode(path, head, [m for _, m in sources],
                                                         audit["decoder_counters"], direct)
        except (OSError, ValueError, TypeError, UnicodeError, sqlite3.Error, zipfile.BadZipFile,
                RuntimeError, EOFError) as err:
            audit["unresolved"].append({"path": str(path), "reason": type(err).__name__})
            continue
        if format_name or records:
            dst = "unresolved" if format_name in ("oversize_candidate", "unrecognized_message_store") else "recognized"
            audit[dst].append(dict(path=str(path), format=format_name, sessions=len(records)))
        elif direct or _discovery.HISTORY.search(path.name) or path.parent.name.casefold() in _discovery.SESSION_DIRS:
            audit["unresolved"].append({"path": str(path), "reason": "unrecognized_or_metadata_only"})
        if records:
            # A downloaded export is still an export inside an application folder.
            if path not in scan.personal:
                for record in records:
                    if (not app or format_name in {"conversation_archive", "claude_chat", "role_markdown"}
                            or record.get("source_format") == "chatgpt_mapping"):
                        _unverified([record])
            data.extend(records)
    check_output(destination, guarded)
    audit["protected_roots"] = sorted(str(p) for p in guarded)
    audit.update(files_probed=nprobe, sources_by_format=dict(sorted(Counter(
        x["format"] for x in audit["recognized"]).items())), unresolved_candidates=len(audit["unresolved"]))
    return data, coverage
