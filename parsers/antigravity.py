"""Local agent step transcripts from the app, CLI and IDE. No cloud access."""
from . import _source_io as source_io
from pathlib import Path
import re

from ._transcript import add_text, close_turn, count, rows, touch, utc
from .common import finish_step, make_step, make_turn

ROOTS = {"antigravity": "antigravity_app", "antigravity-cli": "antigravity_cli",
         "antigravity-ide": "antigravity_ide"}
NAMES = {"transcript.jsonl", "transcript_full.jsonl"}

_ENVELOPE = re.compile(
    r"\A\s*<USER_REQUEST>(.*?)</USER_REQUEST>\s*"
    r"<ADDITIONAL_METADATA>\s*The current local time is:[^\r\n<]*"
    r"(.*?)</ADDITIONAL_METADATA>\s*(?:<USER_SETTINGS_CHANGE>.*?</USER_SETTINGS_CHANGE>\s*)?\Z", re.S,
)
_QUOTED = re.compile(
    r"(?ms)^[ \t]*@\[Quote\] is a \[Text Block\]:[ \t]*(.*?)"
    r"(?=^[ \t]*(?:@\[[^\n\]]+\] is a |The user has uploaded |You can embed this image )|\Z)"
)


def split_desktop_input(text):
    """Separate native references from the request. Never strip a pasted example."""
    if not isinstance(text, str) or not text.lstrip().startswith("<USER_REQUEST>"):
        return text, []
    match = _ENVELOPE.fullmatch(text)
    if not match:
        return text, []
    authored, metadata = match.groups()
    refs = [{"kind": "quoted_reference", "quoted_text": value.strip()}
            for value in _QUOTED.findall(metadata) if value.strip()]
    return authored.strip(), refs


def separate_snapshot_references(session):
    """Repair pre-revision-6 evidence in memory only, including alternate branches."""
    if session.get("client") not in ROOTS.values():
        return
    for group in ("turns", "context_only_turns"):
        for turn in session.get(group, ()):
            for row in (turn, *turn.get("alternate_views", {}).values()):
                old = row.get("user_text")
                body, references = split_desktop_input(old)
                if body != old:
                    row["user_text"] = body
                    if references:
                        row["answer_parts"] = [*(row.get("answer_parts") or []), *references]


def _layout(path):
    parents = path.parents
    if (path.name in NAMES and len(parents) >= 5 and parents[0].name == "logs" and
            parents[1].name == ".system_generated" and parents[3].name == "brain" and
            parents[4].name in ROOTS):
        return ROOTS[parents[4].name], parents[2].name
    return None


def matches_discovered(path, head):
    return _layout(path) is not None


def read_discovered(path, audit):
    path = Path(path)
    layout = _layout(path)
    if not layout:
        return
    # Both forms describe the same trajectory. Fill only attested matching rows.
    compact = path.with_name("transcript.jsonl")
    full = path.with_name("transcript_full.jsonl")
    files = [p for p in (compact, full) if source_io.is_file(p)]
    audit.setdefault("claimed_paths", []).extend(str(p) for p in files)
    events = {}
    for p in files:
        for ordinal, event in enumerate(rows(p, audit), 1):
            index = event.get("step_index")
            if not isinstance(index, int) and p != files[-1]:
                count(audit, "compact_rows_without_native_index")
                continue
            key = (index, event.get("type"), event.get("created_at")) if isinstance(index, int) else (str(p), ordinal)
            events[key] = (p, ordinal, event)
    turns, calls = [], {}
    current = None
    # Dict insertion order preserves unnumbered records. Numbered steps carry native order.
    for p, ordinal, event in sorted(events.values(), key=lambda item: (
            item[2].get("step_index") if isinstance(item[2].get("step_index"), int) else item[1], item[1])):
        typ, source = event.get("type"), event.get("source")
        ts = utc(event.get("created_at"))
        body = event.get("content")
        text = body if isinstance(body, str) else ""
        seq = event.get("step_index")
        mid = f"step-{seq}" if isinstance(seq, int) else None
        truncated = event.get("truncated_fields") or []
        if typ == "USER_INPUT":
            current = None
            if source != "USER_EXPLICIT":
                count(audit, "nonhuman_or_unknown_inputs")
                continue
            original = text
            text, refs = split_desktop_input(text)
            if text == original and text.startswith("<USER_REQUEST>") and text.endswith("</USER_REQUEST>"):
                text = text[len("<USER_REQUEST>"):-len("</USER_REQUEST>")]
            media = [obj for obj in event.get("media") or [] if isinstance(obj, dict)]
            if not text.strip() and not media and not refs:
                continue
            current = make_turn(ts, text)
            if refs:
                current["answer_parts"] = refs
                count(audit, "user_inputs_with_quoted_references")
            current.update(user_message_id=mid, image_count=sum(str(m.get("mime_type", "")).startswith("image/") for m in media),
                           attached_files=[m["uri"] for m in media if isinstance(m.get("uri"),str)],
                           tool_history_status="partial", source_locator={"path":str(p), "record":ordinal, "step_index":seq},
                           user_text_status="source_truncated" if "content" in truncated else "complete")
            turns.append(current)
        elif current is not None and typ == "PLANNER_RESPONSE":
            add_text(current, text, ts, mid)
            if text and "content" in truncated:
                current["messages"][-1]["content_status"] = "source_truncated"
            for call in event.get("tool_calls") or []:
                if not isinstance(call, dict) or not isinstance(call.get("name"), str):
                    continue
                cid = call.get("id") or call.get("call_id")
                if cid and cid in calls:
                    continue
                step = make_step(call["name"], call.get("arguments", call.get("args", {})), ts, "", cid)
                current["steps"].append(step)
                if cid:
                    calls[cid] = (step, current)
            touch(current, ts)
        elif isinstance(event.get("tool_call_id"), str) and event["tool_call_id"] in calls:
            step, owner = calls[event["tool_call_id"]]
            status = event.get("status")
            finish_step(step, body, failed={"DONE":False, "ERROR":True}.get(status))
            step["ended_at"] = ts
            touch(owner, ts)
        elif current is not None:
            count(audit, "unmapped_step_types")
    if turns:
        for turn in turns:
            if turn["timestamp"]:
                close_turn(turn)
        client, sid = layout
        dates = [t["timestamp"] for t in turns if t["timestamp"]]
        yield dict(client=client, session_id=sid, workspace_path="", source_format="antigravity_transcript",
                   source_path=str(files[-1]), source_paths=list(map(str,files)), turns=turns,
                   time_status="dated" if len(dates)==len(turns) else "undated", started_at=min(dates,default=None),
                   ended_at=max((t.get("ended_at") or t["timestamp"] for t in turns if t["timestamp"]),default=None))


def parse(home, audit):
    sources = {}
    for name, client in ROOTS.items():
        root = Path(home)/".gemini"/name
        files = sorted(p for p in source_io.glob(root/"brain", "*/.system_generated/logs/transcript*.jsonl") if p.name in NAMES)
        sources[client] = {"root_present":source_io.is_dir(root), "transcript_files":len(files)}
        for directory in sorted({p.parent for p in files}):
            full = directory/"transcript_full.jsonl"
            yield from read_discovered(full if source_io.is_file(full) else directory/"transcript.jsonl", audit)
    audit["entrances"] = sources
    audit["available"] = any(s["root_present"] for s in sources.values())
