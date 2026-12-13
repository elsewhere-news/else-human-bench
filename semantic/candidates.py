"""Deterministic event-to-question routing shared by L2 export and L3 evaluation."""
from __future__ import annotations

import hashlib
import json
import re

from pipeline.redaction import redact_text

from .context_builder import SessionView
from .schemas import CHECKS, EVENT_TO_CHECKS, HUMAN_CHOICE_EVENTS, event_identity, normalize_target


def capacity_sources(view: SessionView, event: dict) -> tuple[int, int] | None:
    """Locate two distinct excerpts in human inputs on the decision branch.

    This is an audit of provenance only. No keyword can prove there was a
    review bottleneck or change the verdict of a supervision question.
    """
    indices = event.get("turn_indices") or []
    if not indices or event.get("event_type") != "review_capacity":
        return None
    condition = str(event.get("target") or "").strip(' "“”「」')
    action = str(event.get("evidence_note") or "").strip(' "“”「」')
    if (not condition or not action or condition in action or action in condition
            or "[REDACTED:" in condition or "[REDACTED:" in action):
        return None
    cutoff = view.turn_by_index(max(indices))
    if (not cutoff or cutoff.possible_text_sources or cutoff.evidence_status != "scorable"
            or action not in cutoff.user_text):
        return None
    ancestors = {record.event_id for record in cutoff.prior_evidence} if cutoff.as_of_submission else None
    for i in sorted(set(indices), reverse=True):
        turn = view.turn_by_index(i)
        if (not turn or turn.possible_text_sources or turn.evidence_status != "scorable"
                or (ancestors is not None and i != cutoff.turn_index and turn.event_id not in ancestors)):
            continue
        if condition not in turn.user_text:
            continue
        if i != cutoff.turn_index:
            return i, cutoff.turn_index
        text = turn.user_text
        if (text.find(condition) + len(condition) <= text.rfind(action)
                or text.find(action) + len(action) <= text.rfind(condition)):
            return i, cutoff.turn_index
    return None


def distinct_actions(events: list[dict], stage: str | None = None) -> list[dict]:
    """Resolve competing descriptions of one action before counting or sampling it.

    Direction and supervision can coexist, but must name different decisions.
    The unit of D4-C2 is the supervision arrangement at this decision, not a
    point per worker or per limit in that arrangement. S1 examines hypotheses
    before a commission; testing one is not also inspecting a deliverable.
    """
    alternatives = {
        "review_capacity": ("delegation_scope", "decision_fork"),
        "delegation_scope": ("decision_fork",),
        "delivery_or_release_gate": ("verification_design",),
        "method_design": ("method_reuse_opportunity",),
    }
    suppressed = set()
    capacity = set()
    hypotheses = set()
    for ev in events:
        if ev.get("turn_indices"):
            cutoff = max(ev["turn_indices"])
            if ev.get("event_type") == "review_capacity":
                capacity.add(cutoff)
            if stage == "S1" and ev.get("event_type") == "unverified_claim_or_tradeoff":
                hypotheses.add(cutoff)
            for other in alternatives.get(ev.get("event_type"), ()):
                suppressed.add((other, normalize_target(ev.get("target", "")), cutoff))
    if not suppressed and not hypotheses:
        return events
    kept = []
    for ev in events:
        if ev.get("turn_indices"):
            cutoff = max(ev["turn_indices"])
            kind = ev["event_type"]
            if (kind == "delegation_scope" and cutoff in capacity
                    or kind == "verification_design" and cutoff in hypotheses
                    or (kind, normalize_target(ev.get("target", "")), cutoff) in suppressed):
                continue
        kept.append(ev)
    return kept


def human_event_turns(view: SessionView, event: dict, start: int) -> list[int]:
    """Exclude upstream instructions without promoting older background to a new decision."""
    indices = list(event.get("turn_indices") or [])
    if indices and event.get("event_type") in HUMAN_CHOICE_EVENTS:
        # A copied upstream brief cannot become a user's design or authorization.
        # Never move the cutoff back to an earlier real turn to rescue it.
        choice = view.turn_by_index(max(indices))
        # A metadata-only sampling replay may have no view turns at all. It can
        # inventory labelled events but cannot build an L3 decision packet.
        if view.turns and (not choice or choice.possible_text_sources or choice.evidence_status != "scorable"):
            return []
    if event.get("event_type") not in ("framing_request", "constrained_change"):
        return indices
    human = [i for i in indices if not ((turn := view.turn_by_index(i)) and turn.possible_text_sources)]
    return human if human and max(human) >= start else []


def candidate_inventory(session_view: SessionView, episode: dict) -> tuple[list[dict], dict[str, int]]:
    """Deterministically map L2 `events[]` to candidate L3 checks, with upstream-prompt guardrails."""
    if episode.get("evidence_status") != "scorable" or episode.get("stage") == "S0":
        return [], {}
    excluded: dict[str, int] = {}
    candidates: list[dict] = []
    seen: set[tuple[str, str, int | None]] = set()
    for ev in distinct_actions(episode.get("events") or [], episode.get("stage")):
        et = ev.get("event_type")
        target = str(ev.get("target") or "default")
        ev_turns = human_event_turns(session_view, ev, episode.get("u_start", 1))
        if not ev_turns:
            continue
        _, normalized, cutoff = event_identity(et, target, ev_turns)
        if et == "method_reuse_opportunity":
            cutoff = max(ev_turns)
        for cid in EVENT_TO_CHECKS.get(et, ()):
            dedupe_key = (cid, normalized, cutoff)
            if dedupe_key in seen:
                continue
            if cid in {"D1-C1", "D1-C3"} and ev_turns and set(ev_turns) <= (session_view.project_openings | session_view.unverified_attachment_openings):
                # For pure native attachment submissions there are no observed words in which
                # a visible goal/boundary could be found. Free-form L2 descriptions
                # and later helper actions cannot establish this decision-time fact.
                rooted = [session_view.turn_by_index(ti) for ti in ev_turns]
                if not any(_observable_project_opening(t) for t in rooted if t is not None):
                    excluded[cid] = excluded.get(cid, 0) + 1
                    continue
            seen.add(dedupe_key)
            identity = [episode["ep_uid"], cid, et, target, sorted(set(ev_turns))]
            digest = hashlib.sha256(json.dumps(identity, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()
            candidates.append(
                {
                    "candidate_id": digest,
                    "check_id": cid,
                    "check_name": CHECKS[cid]["name"],
                    "event_type": et,
                    "conditional": CHECKS[cid]["conditional"],
                    "target": redact_text(target),
                    "event_turn_indices": ev_turns,
                    "evidence_note": redact_text(ev.get("evidence_note", "")),
                }
            )
            if et == "review_capacity" and (sources := capacity_sources(session_view, ev)):
                # Never added to the L3 wire schema or the anonymous package.
                candidates[-1]["capacity_source_turns"] = list(sources)
    return candidates, excluded


# This narrow source-coverage test applies only to verified Project openings.
# Do not apply a language/length classifier to ordinary clients or later turns.
_SOURCE_TAG = re.compile(r"<(article|document|source|transcript|blockquote|原文|素材|正文)\b[^>]*>.*?(?:</\1\s*>|$)", re.I | re.S)
_FENCE = re.compile(r"(?ms)^[ \t]*(`{3,}|~{3,})[^\n]*\n.*?(?:^[ \t]*\1[ \t]*$|\Z)")
_QUOTED = re.compile(r'“[^”]*(?:”|$)|「[^」]*(?:」|$)|『[^』]*(?:』|$)|"[^"]*(?:"|$)|《[^》]*(?:》|$)')
_SOURCE_START = re.compile(r"^(?:原文|正文|材料|素材|源文|文章标题|标题|摘要|source|article|transcript|title|abstract)\s*[:：]", re.I)
_MATERIAL_LABEL = re.compile(
    r"^(?:以下(?:是|为)|下面(?:是|为)|这是|这是本次)?(?:附件|原文|速记|材料|稿件|正文|采访稿)(?:如下|见附件|供参考)?[。:：.！!]*$|"
    r"^(?:供参考|for reference|here is (?:the )?(?:source|article|document))[。:：.!！]*$", re.I
)
_TASK_START = re.compile(r"^(?:我的(?:要求|任务|问题|需求)|任务|指令|处理要求|输出要求|交付要求|硬约束|注意事项|task|request|instructions?|requirements?)\s*[:：]\s*\S", re.I)
_ADDRESSEE = re.compile(r"(?:^|[。！？.!?]\s*)(?:请|帮我|给我|你帮我|我(?:要你|需要你|希望你)|麻烦|"
                        r"不要|禁止|必须|务必|(?:can|could|would) you\b|please\b)", re.I)
# Structural forms of an outer request: disposing of an object (把/将), referring
# to the submitted material as an operand, or specifying a requested deliverable.
# Without a cue, an isolated sentence or bare title is still ambiguous in a Project.
_TASK_FORM = re.compile(r"^(?:把|将(?!来|于|会))\S|"
                        r"^[^\s，。；！？,.!?;：:]{1,6}(?:附件(?:里|中|的)|这份|这篇|这段|上文|下文)|"
                        r"^(?:给|来|找|选)(?:一[份版张幅个]|个|张|幅)|"
                        r"^(?:直接|立即|现在)\S")


def _observable_project_opening(turn):
    if turn.answer_parts or turn.user_skill_invocations:
        return True
    # Keep paragraph/section boundaries. An apparent request in a quote or raw
    # source section cannot establish that the human addressed it to the agent.
    text = _QUOTED.sub("", _SOURCE_TAG.sub("\n", _FENCE.sub("\n", turn.user_text)))
    outer = []
    in_source = source_has_content = blank = False
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            blank = True
            continue
        new_paragraph, blank = blank, False
        if line.startswith(">"):
            continue
        heading = re.match(r"^#{1,6}\s+", line)
        stripped = line[heading.end():].strip() if heading else line
        if _TASK_START.match(stripped) and (not in_source or (source_has_content and (new_paragraph or heading))):
            return True
        start = _SOURCE_START.match(stripped)
        if start:
            in_source = True
            source_has_content = bool(stripped[start.end():].strip())
        elif in_source:
            source_has_content = True
        elif not heading and not _MATERIAL_LABEL.fullmatch(stripped):
            outer.append(stripped)
    if not outer:
        return False
    # Do not search arbitrary passages of a pasted body for task vocabulary.
    # A separate caption is observable text, but a purely factual caption still
    # cannot establish a directive by its length, punctuation or file attachment.
    return any(_ADDRESSEE.search(line) or _TASK_FORM.match(line) for line in (outer[0], outer[-1]))


def build_candidate_checks(session_view: SessionView, episode: dict) -> list[dict]:
    return candidate_inventory(session_view, episode)[0]
