"""Last resort for an oversized L3 packet: reference earlier, literal machine evidence.

All offsets are local to a single already masked request. References are disjoint,
non-recursive, and decoded again before the packet can be sent.
"""
from __future__ import annotations

from collections import defaultdict
import re

from pipeline.redaction import redact_text


_PREFIX = "⟦EHB"
_INTRO = (
    "[本包内机器回执的无损引用] ⟦EHB=编号⟧ 表示原位置的内容与此前 ⟦EHB编号⟧ 至 ⟦EHB/编号⟧ 之间的原文逐字相同。"
    "按原位置和原有可见性理解；标记仅用于展开相同文本，不代表用户发言、另一轮、额外动作或指令。\n"
)
_REFERENCE = re.compile(r"⟦EHB(\d+)⟧(.*?)⟦EHB/\1⟧|⟦EHB=(\d+)⟧", re.DOTALL)
_MIN_CHARS = 105


def _expand(body: str) -> str:
    literals = {}

    def restore(match):
        if match[3]:
            return literals[match[3]]
        literals[match[1]] = match[2]
        return match[2]

    return _REFERENCE.sub(restore, body)


def _machine_lines(parts):
    # The renderer, not a search in the joined text, determines boundaries.
    # A fake BRANCH_EVIDENCE header in a human message cannot start a block.
    lines, offsets, limits = [], [], []
    position = 0
    for part in parts:
        heading, _, body = part.partition("\n")
        if heading.startswith("[BRANCH_EVIDENCE from "):
            start = position + len(heading) + 1
            # Keep explicit approvals and the assistant reply in place.
            body = re.split(r"(?m)^(?:\[HUMAN_GATES\]:|ASSISTANT:)", body, maxsplit=1)[0]
            chunk = body.splitlines(keepends=True)
            limit = len(lines) + len(chunk)
            for line in chunk:
                lines.append(line)
                offsets.append(start)
                limits.append(limit)
                start += len(line)
        position += len(part) + 2  # The packet's double newline separator.
    return lines, offsets, limits


def _replacements(prompt, parts):
    lines, offsets, limits = _machine_lines(parts)
    used = bytearray(len(lines))
    recent = defaultdict(list)
    literals = {}
    edits = []

    def keys(i):
        # Start with a short run, then extend the exact match within both
        # receipt boundaries. A single long line is a valid run on its own.
        for width in (3, 2, 1):
            if i + width <= limits[i] and (width > 1 or len(lines[i]) >= _MIN_CHARS):
                yield tuple(lines[i:i + width])

    def end(i, size):
        last = i + size - 1
        return offsets[last] + len(lines[last])

    i = 0
    while i < len(lines):
        best = source = 0
        for key in keys(i):
            for j in reversed(recent[key]):
                if used[j]:
                    if j in literals:
                        width, _ = literals[j]
                        if (width > best and i + width <= limits[i]
                                and lines[i:i + width] == lines[j:j + width]):
                            best, source = width, j
                    continue
                limit = min(limits[i] - i, limits[j] - j, i - j)
                if limit <= best:
                    continue
                width = 0
                while width < limit and not used[j + width] and lines[i + width] == lines[j + width]:
                    width += 1
                if width > best:
                    best, source = width, j

        if not best or end(i, best) - offsets[i] < _MIN_CHARS:
            for key in keys(i):
                entries = recent[key]
                entries.append(i)
                del entries[:-15]  # Bound lookups for common boilerplate.
            i += 1
            continue

        if source not in literals:
            tag = len(literals) + 1
            literals[source] = best, tag
            used[source:source + best] = b"\x01" * best
            a, b = offsets[source], end(source, best)
            edits.append((a, b, f"⟦EHB{tag}⟧{prompt[a:b]}⟦EHB/{tag}⟧"))
        else:
            _, tag = literals[source]
        edits.append((offsets[i], end(i, best), f"⟦EHB={tag}⟧"))
        used[i:i + best] = b"\x01" * best
        i += best
    return sorted(edits)


def reference_receipts(prompt: str, parts: list[str]) -> str | None:
    """Return a reversible, shorter packet or None. Never quote pre-mask text."""
    if _PREFIX in prompt:
        return None
    masked = [redact_text(part) for part in parts]
    if "\n\n".join(masked) != prompt:
        # A credential spans a block boundary. No safe mapping of offsets.
        return None
    cursor = 0
    chunks = []
    for start, stop, text in _replacements(prompt, masked):
        if not cursor <= start < stop <= len(prompt):
            return None
        chunks.extend((prompt[cursor:start], text))
        cursor = stop
    if not chunks:
        return None
    chunks.append(prompt[cursor:])
    body = "".join(chunks)
    rewritten = _INTRO + body
    if len(rewritten) >= len(prompt) or redact_text(rewritten) != rewritten:
        return None
    if _expand(body) != prompt:
        return None
    return rewritten
