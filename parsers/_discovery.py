"""Locate native stores and transcript-like files without requiring a client name."""
import json
import re
import zipfile
from collections import Counter, defaultdict
from pathlib import Path

from . import _source_io as source_io
from . import _exports, _opencode, claude_code, codex, kimi_code
from ._local_sqlite import read_database
from ._transcript import rows

# These trees contain dependencies, generated outputs, system state or credentials.
# Explicit sources can point inside a normally omitted location.
SKIP = {".git",".svn","node_modules",".venv","venv","__pycache__",".cache",".npm",".nvm",".rustup",
        ".cargo",".ssh",".gnupg",".aws",".kube",".docker",".Trash",".DS_Store","Keychains","Keychain",
        "Mail","Messages","AddressBook","Calendars","Cookies","WebKit","GPUCache","Code Cache","Cache",
        "Caches","Crashpad","DerivedData","Service Worker","DawnGraphiteCache","DawnWebGPUCache",
        "IndexedDB","Local Storage","Session Storage","blob_storage","CacheStorage","extensions","skills",
        "Telemetry","telemetry","logs-crash","backups-tmp",".lark-cli",".supabase",".gitconfig",".codex-memory-backup","test","tests","fixtures","site-packages","dist","node_modules.asar","Pods",".next",".build"}
HISTORY = re.compile(r"chat|conversation|transcript|session|rollout|dialog|message|trajectory|history|交谈|聊天|会话|对话",re.I)
SECRETS = re.compile(r"credential|cookie|password|keychain|private.key|(^|[_.-])(oauth|auth|tokens?|secrets?|login)([_.-]|$)",re.I)
ASSET = {".png",".jpg",".jpeg",".gif",".mp4",".mov",".mp3",".wav",".pdf",".docx",".xlsx",".pptx",
         ".dmg",".exe",".binmodel",".ttf",".woff",".woff2",".py",".js",".map",".pyc",".so",".dylib"}
DB_SUFFIXES = {".db",".sqlite3",".sqlite",".vscdb",".store"}
PRIVATE = ("credentials","secrets","keychain","safe-storage","auth","oauth","identity","ssh")
LIMIT = 128 * 1024 * 1024


REPOSITORY_OUTPUTS = Path(__file__).absolute().parents[1] / "outputs"


def output_mode(folder, files):
    if not {"manifest.json", "canonical_sessions.jsonl"} <= set(files):
        return None
    try:
        with source_io.open_file(folder/"manifest.json", "rb") as stream:
            meta = json.loads(stream.read(65536))
        if meta.get("project") == "else human bench":
            if (meta.get("pipeline_mode") == "l1-only" and meta.get("schema_version") == 2
                    and "canonical_sessions.jsonl" in meta.get("files", {})):
                return "l1-only"
            if "raw_telemetry.json" in files:
                return "full"
    except (ValueError, OSError, TypeError, AttributeError):
        pass
    return None


def managed_output(folder, files):
    return output_mode(folder, files) is not None


SESSION_DIRS = frozenset({"sessions", "chats", "conversations", "transcripts", "chatlogs", "threads"})
_APP_BASES = (".config", ".local/share", ".local/state", "Library/Application Support",
              "AppData/Local", "AppData/Roaming")
_OMIT = {name.casefold() for name in SKIP} | set(PRIVATE)
_RESERVED = {"manifest.json", "canonical_sessions.jsonl", "tool_evidence.sqlite", "l2_episodes.jsonl",
             "l3_judgements.jsonl", "score_report.json", "l2_manifest.json", "l3_manifest.json"}
_METADATA = {".claude.json", "config.json", "settings.json", "credentials.json", "accounts.json",
             "package-lock.json", "tsconfig.json", "package.json", "anonymous_submission.json"}


def _app_stores(home, native):
    """Only try dedicated store names. Never descend into ordinary home folders."""
    for base in (home, *(home / item for item in _APP_BASES)):
        for name in source_io.names(base):
            if base == home and (not name.startswith(".") or name in _APP_BASES):
                continue
            key = name.casefold()
            if (key in _OMIT or key.startswith(("com.apple.", "group.com.apple.", ".openclaw-"))
                    or SECRETS.search(name) or key in {"else-human-bench", ".local", ".config"}
                    or any(token in key for token in ("smartemail", "outlook", "whatsapp", "telegram",
                                                       "wechat", "xinwechat", "lark.cli"))):
                continue
            app = base / name
            if app in native or not source_io.is_dir(app):
                continue
            for sub in sorted(SESSION_DIRS):
                if source_io.is_dir(app / sub):
                    yield app / sub


def _candidate(path, *, dedicated, direct=False):
    name = path.name.casefold()
    if (name in _METADATA or name in _RESERVED or SECRETS.search(name)
            or name.endswith(("-shm", "-wal", "-journal")) or path.suffix.lower() in ASSET):
        return False
    if direct:
        return True
    ext = path.suffix.lower()
    if ext in {".jsonl", ".ndjson", ".dsh"} or ".jsonl." in name:
        return True
    if ext in {".zst", ".zstd"}:
        return name.startswith("rollout-")
    if ext in DB_SUFFIXES:
        return bool(HISTORY.search(name) or name in {"opencode.db", "state.db"} or dedicated)
    if ext == ".zip":
        return False  # Only a deliberately selected file may be an archive.
    if ext in {".json", ".md", ".txt", ".log"}:
        return bool(HISTORY.search(name) or (dedicated and ext == ".json"))
    return False


def candidates(home, extras, covered, destination, audit, *, env_roots=(), native=(), sources_only=False):
    """Find local application histories. A directory selection only widens discovery."""
    paths, roots, visited = set(), set(), set()
    skipped = Counter()
    personal_stores = set()
    errors = audit.setdefault("inaccessible", [])
    native = set(native) | {home/".codex", home/".claude", home/".kimi-code"}

    def scan(root, *, personal=False, depth=0):
        if root in visited or root == destination or root == REPOSITORY_OUTPUTS:
            return
        if depth > source_io.MAX_DEPTH:
            source_io.skip("depth_limit", root)
            return
        visited.add(root)
        names = set(source_io.names(root))
        if (names.intersection(_RESERVED - {"manifest.json"}) or
                names.intersection({".semantic-cache-init.lock", ".bridge.lock", ".publish.lock", ".research-consent.json"}) or
                any(n.startswith(("semantic_cache", "canary_cache")) and n.endswith(".sqlite")
                    for n in names) or
                ("eval" in names and {"snapshot", "cache"}.intersection(names))):
            skipped["bench_artifacts"] += 1
            return
        codex_store = bool({"state_5.sqlite", "thread_history_1.sqlite"} & names)
        if codex_store:
            roots.add(root)
        dedicated = personal or root.name.casefold() in SESSION_DIRS
        for name in names:
            path = root / name
            key = name.casefold()
            if (path == destination or path in covered or path == REPOSITORY_OUTPUTS or
                    key in _OMIT or key.endswith((".app", ".bundle", ".framework", ".photoslibrary")) or
                    (codex_store and key in {"sessions", "archived_sessions", "state_5.sqlite",
                                             "thread_history_1.sqlite", "external_agent_session_imports.json"})):
                continue
            if source_io.is_dir(path):
                scan(path, personal=personal, depth=depth+1)
            elif _candidate(path, dedicated=dedicated) and source_io.is_file(path):
                paths.add(path)

    if not sources_only:
        stores = set(_app_stores(home, native))
        # Alternate layouts with a known native schema, outside the generic session trees.
        stores.add(home / ".qoder/projects")
        for store in sorted(stores):
            if source_io.is_dir(store):
                personal_stores.add(store)
                scan(store, personal=True)
        databases = {home/".hermes/state.db", home/".local/share/opencode/opencode.db"}
        for root in env_roots:
            databases.add(root/"opencode/opencode.db")
        for db in sorted(databases):
            if db not in covered and source_io.is_file(db):
                personal_stores.add(db)
                paths.add(db)
    for root in extras:
        if source_io.is_file(root):
            if root not in covered and _candidate(root, dedicated=False, direct=True):
                paths.add(root)
            elif root not in covered:
                source_io.skip("non_transcript", root)
        elif source_io.is_dir(root):
            scan(root)
        else:
            errors.append({"reason":"unavailable_source"})
    audit["skipped_bench_output_trees"] = dict(skipped)
    audit["scan_roots"] = [str(p) for p in ([] if sources_only else [home]) + list(extras)]
    audit["local_application_stores"] = sorted(map(str, personal_stores))
    audit["excluded_directory_names"] = sorted(SKIP)
    return sorted(paths), sorted(roots)


def tables(db):
    result={}
    # Use actual tables alone. Do not evaluate a view or a schema-provided expression.
    for row in db.execute("select name,sql from sqlite_master where type='table'"):
        name,sql=row
        if not re.fullmatch(r"[A-Za-z0-9_]+",name) or "virtual table" in (sql or "").lower():
            continue
        if name.lower() in {"session","sessions","chat","chats","conversation","conversations","messages","message","part"}:
            result[name.lower()]={r[1] for r in db.execute('pragma table_info("'+name+'")')}
    return result


def _hermes_local_sessions(db, schema):
    # Hermes shares one SQLite store across local CLI, messenger gateways and
    # background sessions. Do not infer the person who wrote a remote message
    # from possession of the database or from an explicit file import.
    if not ({"id", "source", "user_id", "started_at", "parent_session_id"} <= schema.get("sessions", set())
            and {"session_id", "role", "content", "timestamp", "tool_calls", "tool_call_id"}
            <= schema.get("messages", set())):
        return None
    local_sources = {"cli", "tui", "desktop"}
    cols = schema["sessions"]
    origin = "created_source" if "created_source" in cols else "source"
    chat = "NULLIF(chat_id, '') IS NOT NULL" if "chat_id" in cols else "0"
    query = f"""SELECT id, lower(source), lower({origin}), NULLIF(user_id, '') IS NOT NULL,
                       parent_session_id IS NOT NULL, {chat}
                  FROM sessions"""
    return {sid for sid, source, created, actor, child, chat_id in db.execute(query)
            if source in local_sources and (not created or created in local_sources)
            and not (actor or child or chat_id)}


def sql_sessions(db,schema,path,audit):
    if _opencode.matches(schema):
        yield from _opencode.sessions(db,path,audit)
        return
    for name in ("messages","message"):
        cols=schema.get(name,set())
        role=next((k for k in ("role","author_role","sender_role") if k in cols),None)
        body=next((k for k in ("content","text","body") if k in cols),None)
        sid=next((k for k in ("session_id","conversation_id","chat_id","thread_id") if k in cols),None)
        if not (role and body and sid):
            continue
        if not db.execute(f'SELECT 1 FROM "{name}" WHERE "{role}" IN (\'assistant\',\'model\',\'ai\') LIMIT 1').fetchone():
            continue
        stamp=next((k for k in ("timestamp","created_at","create_time","time") if k in cols),None)
        fields=[sid,role,body]+([stamp] if stamp else [])+(["id"] if "id" in cols else [])
        query='select '+','.join('"'+f+'"' for f in fields)+' from "'+name+'" order by '+','.join('"'+k+'"' for k in [sid,*([stamp] if stamp else []),*(["id"] if "id" in cols else [])])
        groups=defaultdict(list)
        for row in db.execute(query):
            content=row[body]
            if not isinstance(content,str):
                continue
            if content.lstrip().startswith(("[","{")):
                try:
                    content=json.loads(content)
                except ValueError:
                    pass
            groups[row[sid]].append(dict(role=row[role],content=content,timestamp=row[stamp] if stamp else None,
                                         id=row["id"] if "id" in cols else None))
        hermes_local = _hermes_local_sessions(db, schema)
        for key,messages in groups.items():
            for session in _exports.exports(dict(session_id=key,messages=messages),path,audit):
                if hermes_local is not None and key not in hermes_local:
                    session.update(ownership_status="unverified", ownership_reason="hermes_actor_not_established")
                yield session
        return


def _native_claude(head):
    return b'"sessionId"' in head and (b'"isSidechain"' in head or b'"parentUuid"' in head) and b'"type"' in head


def _codex_rollout_header(head):
    for line in head.splitlines()[:3]:
        if b'"session_meta"' not in line:
            continue
        try:
            row = json.loads(line)
        except (ValueError, UnicodeError):
            # The startup context can be longer than the probe. The dedicated
            # reader checks the complete header; both keys must be present.
            return bool(re.search(rb'"type"\s*:\s*"session_meta"', line)
                        and re.search(rb'"payload"\s*:\s*\{', line))
        if isinstance(row, dict) and row.get("type") == "session_meta" and isinstance(row.get("payload"), dict):
            return True
    return False


def _rollout(path,audit):
    try:
        m=codex._meta(path)
    except (KeyError, AttributeError) as error:
        raise ValueError("Invalid agent rollout header") from error
    if not m or codex._source_class(m):
        return
    sid=m.get("id") or m.get("session_id")
    if not sid:
        return
    conv=codex._Conversation(m.get("cwd") or "",None)
    issues=Counter()
    codex._read_rollout(path,conv,issues)
    for k,v in issues.items():
        audit[k]=audit.get(k,0)+v
    turns=conv.build()
    if turns:
        session = dict(client="codex",session_id=sid,turns=turns,workspace_path=m.get("cwd"),source_path=str(path),source_format="rollout",
                   started_at=turns[0]["timestamp"],ended_at=max(t["ended_at"] for t in turns),
                   headless_exec=m.get("source")=="exec",forked_from_id=m.get("forked_from_id"),
                   unassigned_steps=conv.unassigned_steps,unassigned_messages=conv.unassigned_messages,
                   control_events=conv.controls)
        if conv.unattributed:
            session["unallocated_usage"] = codex._sum_usage(conv.unattributed)
            session["unallocated_usage_events"] = conv.unallocated_usage_events
        yield session


def decode(path,head,plugins,audit,forced):
    """Return (recognized protocol, sessions). The dispatcher never executes file contents."""
    for plug in plugins:
        match=getattr(plug,"matches_discovered",None)
        if match and match(path,head):
            return plug.__name__.split(".")[-1],list(plug.read_discovered(path,audit))
    ext=path.suffix.lower()
    if ext in {".md",".txt"} and (forced or HISTORY.search(str(path.name))):
        decoded = head.decode("utf-8-sig","replace")
        if any(_exports._ROLE_HEADING.fullmatch(line.strip()) for line in decoded.splitlines()):
            result = list(_exports.markdown_export(path,audit))
            if result:
                return "role_markdown",result
    if head.startswith(b"SQLite format 3\x00"):
        with read_database(path,audit) as db:
            schema=tables(db)
            if _opencode.matches(schema):
                return "opencode",list(_opencode.sessions(db,path,audit))
            if {"messages","message"}.intersection(schema):
                records=list(sql_sessions(db,schema,path,audit))
                return ("role_sqlite" if records else "unrecognized_message_store"),records
        return None,[]
    if ext == ".zip" and head.startswith(b"PK"):
        results=[]; found=False
        with source_io.open_file(path, "rb", limit=source_io.ARCHIVE_LIMIT) as source, zipfile.ZipFile(source) as archive:
            if (len(archive.infolist()) > 10_000 or
                    sum(entry.file_size for entry in archive.infolist()) > source_io.ARCHIVE_LIMIT):
                source_io.skip("archive_limit", path)
                return "oversize_candidate", []
            for item in sorted(archive.infolist(),key=lambda i:i.filename):
                if not re.fullmatch(r"conversations(?:[-_][0-9]+)?\.json",Path(item.filename).name,re.I):
                    continue
                found=True
                if item.file_size > LIMIT or item.flag_bits & 1:
                    source_io.skip("oversize_or_encrypted_member", path)
                    return "unrecognized_message_store", []
                with archive.open(item) as stream:
                    obj=json.load(stream)
                    # Let richer matching native exports override generic schemas.
                    if any(isinstance(v,dict) and "chat_messages" in v for v in (obj if isinstance(obj,list) else [obj])):
                        from . import claude_chat
                        loader=getattr(claude_chat,"export_sessions",None)
                        if loader:
                            for entry in loader(obj,path,audit):
                                entry["archive_member"] = item.filename
                                results.append(entry)
                            continue
                        audit.setdefault("unsupported_archive_members",[]).append(str(path)+"!"+item.filename)
                    for entry in _exports.exports(obj,path,audit):
                        entry["archive_member"] = item.filename
                        results.append(entry)
        return ("conversation_archive" if found else None),results
    maybe_json=head.lstrip().startswith((b"{",b"["))
    if maybe_json and _codex_rollout_header(head):
        return "codex_rollout",list(_rollout(path,audit))
    if (ext in {".zst",".zstd"} and path.name.startswith("rollout-")):
        return "codex_rollout",list(_rollout(path,audit))
    if _native_claude(head):
        if "subagents" in path.parts or path.name.startswith("agent-"):
            return "background",[]
        result=claude_code._parse_file(path,audit,{},set())
        return "claude_jsonl",[result] if result else []
    if maybe_json and b'"protocol_version"' in head and (b'"turn.prompt"' in head or path.name=="wire.jsonl"):
        if path.parent.parent.name=="agents" and path.parent.name!="main":
            return "background",[]
        result=kimi_code._parse_wire(path.parent.parent.parent,path,audit)
        return "kimi_wire",[result] if result else []
    if not maybe_json:
        return None,[]
    # Do not read entire unrelated JSON documents. An explicit source is always probed.
    signatures=(b'"messages"',b'"mapping"',b'"conversations"',b'"role"',b'"author"')
    if not forced and not any(x in head for x in signatures) and not HISTORY.search(path.name):
        return None,[]
    if ext in (".jsonl",".ndjson") or ".jsonl." in path.name:
        value=list(_exports.jsonl_groups(rows(path,audit),path,audit))
    else:
        if source_io.file_stat(path).st_size>LIMIT:
            return "oversize_candidate",[]
        try:
            with source_io.open_file(path, "rb", limit=LIMIT) as stream:
                obj=json.load(stream)
        except json.JSONDecodeError as err:
            if err.msg!="Extra data":
                return None,[]
            value=list(_exports.jsonl_groups(rows(path,audit),path,audit))
        else:
            value=list(_exports.exports(obj,path,audit))
    return ("role_transcript" if value else None),value
