"""Local-only frame diagnostics for possible method decisions.

A write is evidence of a tool action, never proof of who designed a method.
These flags are not passed to the segmenter or judge. They contain no payloads,
and only aggregate counts are persisted with a report.
"""
from __future__ import annotations

from pathlib import PurePosixPath

from metrics.assets import SCAFFOLD, skill_at_path, temporary_file
from metrics.evidence import material_events
from metrics.facts import instant, outcome
from pipeline.context import identity_scope

_RULES = {"agents.md", "claude.md", "gemini.md", ".cursorrules", "cursorrules"}
_METHOD_KINDS = {"skill", "template", "rules", "guidelines", "command"}


def _method_object(item):
    if item.kind != "file":
        return item.asset_kind in _METHOD_KINDS
    path = PurePosixPath(item.label.replace("\\", "/"))
    parents = {part.casefold() for part in path.parts[:-1]}
    if (temporary_file(str(path)) or parents.intersection({".system", ".git", "node_modules", ".venv"})
            or path.name.casefold().startswith(".env") or "[REDACTED:" in item.label):
        return False
    return (item.asset_kind in _METHOD_KINDS or path.name.casefold() in _RULES or "templates" in parents
            or bool(skill_at_path(str(path))))


def _observed_writes(session):
    for turn in session.get("turns") or ():
        if (turn.get("possible_text_sources") or turn.get("delegated_predecessor")
                or turn.get("auto_injected") or turn.get("actor", "human") not in {"human", "user"}
                or turn.get("text_observed") is False or turn.get("user_text_status") in {"metadata_only", "unknown"}):
            continue
        for step in turn.get("steps") or ():
            if (step.get("is_system_injected") or step.get("is_scaffold") or step.get("counting_only_branch")
                    or outcome(step) != "success" or SCAFFOLD.search(str(step.get("command") or ""))):
                continue
            if not (step.get("write_paths") or step.get("is_write") or step.get("material_objects")):
                continue
            for obj in material_events(step, "write", session, session.get("source_home")):
                if _method_object(obj):
                    yield obj.key


def method_change_keys(sessions):
    """Identify sessions that touched durable method material without judging them."""
    keys = set()
    for session in sessions:
        if (session.get("is_system_noise") or session.get("headless_exec")
                or session.get("ownership_status") in {"unknown", "unverified", "unassigned"}
                or session.get("text_observed") is False):
            continue
        if next(_observed_writes(session), None) is not None:
            keys.add(f"{session['client']}:{session['session_id']}")
    return keys


def design_coverage(pairs, leads):
    """Count reviewed candidate sessions found outside the pre-existing leads.

    A session can propose several designs. This is pre-sampling coverage, not
    the number of choices later credited. Only counts leave this function.
    """
    if leads is None:
        return None
    design_sessions = {view.target_key for view, record in pairs
                       if any(candidate["event_type"] == "method_design"
                              for arc in record["episodes"] for candidate in arc.get("candidate_checks", ()))}
    return {"candidate_sessions": len(design_sessions),
            "without_lead": len(design_sessions.difference(leads))}


def linked_method_keys(sessions, telemetry, candidates):
    """Find a conservative subset with a later independent M5 read or invocation.

    Never use a cross-account or cross-client path coincidence to credit a person.
    The same path can hold different versions, so this is a coverage diagnostic.
    """
    keys = set()
    evidence = ((telemetry.get("M5") or {}).get("codify_to_reuse_conversion") or {}).get("evidence")
    if not isinstance(evidence, list):
        return None
    if not candidates or not evidence:
        return keys
    by_key = {(s["client"], s["session_id"]): s for s in sessions}
    writes = {}
    for row in evidence:
        if not isinstance(row, dict):
            continue
        try:
            before, after = instant(row.get("written_at")), instant(row.get("read_at"))
        except (TypeError, ValueError, AttributeError):
            continue
        if not before or not after or before >= after:
            continue
        if not all(isinstance(row.get(k), list) and all(isinstance(i, str) for i in row[k])
                   for k in ("writing_session", "reading_session", "object")):
            continue
        writer = tuple(row.get("writing_session") or ())
        reader = tuple(row.get("reading_session") or ())
        if (writer not in by_key or reader not in by_key or writer == reader or writer[0] != reader[0]
                or identity_scope(by_key[writer]) != identity_scope(by_key[reader])):
            continue
        key = ":".join(writer)
        if key not in candidates:
            continue
        if writer not in writes:
            writes[writer] = set(_observed_writes(by_key[writer]))
        if tuple(row.get("object") or ()) in writes[writer]:
            keys.add(key)
    return keys
