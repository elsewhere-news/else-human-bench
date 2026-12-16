"""Design 8. Fixed-size draws with exact probabilities for both stages.

These functions take only structural session fields, pre-judgement candidate
labels and masked request lengths. Probabilities stay rational until the scoring boundary. In particular,
a point carrying three checks is one draw, with one conditional probability.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
from fractions import Fraction
import hashlib
import math

from .l3_judge import decision_point_id, group_candidates_by_decision
from .schemas import CHECKS

MAX_SESSIONS = 260
MAX_DECISIONS = 555
COMBINED_LIMIT = 695
LARGE_SESSION_MULTIPLE = 6
# Integer units for 1:1.5:1.5:1.5 in Standard and 1:2:2:2 in Light.
DEPTH_PRIORITIES = {"1-2": 2, "3-6": 3, "7-20": 3, "21+": 3}
LIGHT_DEPTH_PRIORITIES = {"1-2": 1, "3-6": 2, "7-20": 2, "21+": 2}


def budgets(readable: int) -> tuple[int, int]:
    """Reallocate up to 120 of the previous 555 point slots to session coverage."""
    if type(readable) is not int or readable < 0:
        raise ValueError("Readable count must be a nonnegative integer")
    return MAX_SESSIONS, min(MAX_DECISIONS, COMBINED_LIMIT - min(readable, MAX_SESSIONS))


@dataclass(frozen=True)
class Session:
    key: str
    month: str
    client: str
    depth: str
    turns: int


@dataclass(frozen=True)
class Block:
    """Same candidate questions and action routes within one session."""

    questions: tuple[str, ...]
    actions: tuple[str, ...]
    points: tuple[str, ...]


def population(sessions):
    """Keep empty-of-candidates sessions in the readable population."""
    from .sampler import _session_id, depth_bucket_for_session, is_scorable_session, month_bucket_for_session

    result = {}
    for row in sessions:
        if not is_scorable_session(row)[0]:
            continue
        key = _session_id(row)
        if key in result:
            raise ValueError("Duplicate session in population")
        turns = int(row.get("human_turn_count") or len(row["turns"]))
        if turns < 1:
            raise ValueError("Invalid session depth")
        result[key] = Session(key, month_bucket_for_session(row), row["client"], depth_bucket_for_session(row), turns)
    return result


def candidate_blocks(episodes):
    """Group the L2 candidate inventory without looking at a single verdict."""
    groups = defaultdict(list)
    seen = set()
    for arc in episodes:
        for cutoff, group in group_candidates_by_decision(arc, arc["candidate_checks"]):
            uid = decision_point_id(arc["ep_uid"], cutoff)
            if uid in seen:
                raise ValueError("Duplicate decision in session")
            seen.add(uid)
            questions = tuple(sorted({c["check_id"] for c in group}))
            actions = tuple(sorted({c["event_type"] for c in group}))
            groups[questions, actions].append(uid)
    return tuple(Block(q, a, tuple(ids)) for (q, a), ids in groups.items())


def _validate_limit(limit):
    if limit is not None and (type(limit) is not int or limit < 1):
        raise ValueError("Use a positive integer cap or None for a census")


def _probabilities(sizes, mass, limit):
    """Find p_i = min(1, lambda * mass_i) with sum(size_i * p_i) == limit."""
    _validate_limit(limit)
    total = sum(sizes.values())
    if limit is None or total <= limit:
        return dict.fromkeys(sizes, Fraction(1))
    remaining = limit
    weight = sum(sizes[k] * mass[k] for k in sizes)
    probabilities = {}
    for k in sorted(sizes, key=mass.get, reverse=True):
        if remaining * mass[k] >= weight:
            probabilities[k] = Fraction(1)
            remaining -= sizes[k]
            weight -= mass[k] * sizes[k]
        else:
            probabilities[k] = Fraction(remaining * mass[k], weight)
    return probabilities


def _rank(key):
    return hashlib.sha256(repr(key).encode()).digest()


def _coin(key, numerator, denominator):
    """Compare a keyed uniform binary fraction with an exact rational threshold."""
    stream = hashlib.shake_256(repr(key).encode())
    length = 16
    while True:
        u = int.from_bytes(stream.digest(length), "big")
        threshold = numerator << (8 * length)
        if (u + 1) * denominator <= threshold:
            return True
        if u * denominator >= threshold:
            return False
        length *= 2


def _quotas(sizes, probabilities, salt):
    """Round counts jointly, keeping floor/ceil bounds for every nested stratum.

    Each merge sends at most one undecided seat up the tree. For remainders
    a,b with a+b <= 1 the left side retains the seat with probability a/(a+b).
    For a+b > 1, give the left side a full seat with probability (1-b)/(2-a-b)
    and pass the residual to the other side. In both cases each side keeps
    its expectation. The total is integral, so no residual reaches the root.
    """
    denominator = math.lcm(*(p.denominator for p in probabilities.values()))
    quotas = {}

    def merge(left, right, boundary):
        if not left or not right:
            return left or right
        i, a = left
        j, b = right
        total = a + b
        if total <= denominator:
            winner = i if _coin((salt, boundary), a, total) else j
            if total < denominator:
                return winner, total
            quotas[winner] += 1
            return None
        if _coin((salt, boundary), denominator - b, 2 * denominator - total):
            i, j = j, i
        quotas[j] += 1
        return i, total - denominator

    # Boundaries are keyed by the first differing field. Shared prefixes are
    # merged first. A local edit keeps the other boundaries and random bits.
    stack = []
    carry = previous = None
    for key in sorted(sizes):
        p = probabilities[key]
        quotas[key], remainder = divmod(sizes[key] * p.numerator * (denominator // p.denominator), denominator)
        if previous is not None:
            level = next(i for i, (a, b) in enumerate(zip(previous, key)) if a != b)
            boundary = key[:level + 1]
            priority = (level, _rank(boundary))
            while stack and stack[-1][0] >= priority:
                _, split, left = stack.pop()
                carry = merge(left, carry, split)
            stack.append((priority, boundary, carry))
        previous = key
        carry = (key, remainder) if remainder else None
    while stack:
        _, split, left = stack.pop()
        carry = merge(left, carry, split)
    if carry is not None:
        raise ArithmeticError("Non-integral total sampling quota")
    return quotas


def select_sessions(frame, seed, limit, *, inclusion=None, light=False):
    """Sample readable sessions across month, client and depth. No L2 input."""
    _validate_limit(limit)
    if limit is None or len(frame) <= limit:
        result = dict.fromkeys(frame, Fraction(1))
        if inclusion is not None:
            inclusion.update(result)
        return result

    # A single session this large counts for six or more ordinary shares of
    # all turns. At most one sixth of the budget can be taken by this rule.
    cutoff = LARGE_SESSION_MULTIPLE * sum(s.turns for s in frame.values())
    result = {}
    cells = defaultdict(list)
    for s in frame.values():
        if s.turns * limit >= cutoff:
            result[s.key] = Fraction(1)
        else:
            cells[s.month, s.client, s.depth].append(s.key)
    sizes = {k: len(ids) for k, ids in cells.items()}
    depth = LIGHT_DEPTH_PRIORITIES if light else DEPTH_PRIORITIES
    priority = {k: depth[k[2]] for k in cells}
    p = _probabilities(sizes, priority, limit - len(result))
    if inclusion is not None:
        inclusion.update(result)
        for key, ids in cells.items():
            inclusion.update(dict.fromkeys(ids, p[key]))
    quotas = _quotas(sizes, p, ("session", str(seed)))
    for key, ids in cells.items():
        n = quotas[key]
        if 0 < n < len(ids):
            ids = sorted(ids, key=lambda uid: _rank(("session-rank", str(seed), uid)))
        result.update(dict.fromkeys(ids[:n], p[key]))
    return result


def length_band(chars: int) -> int:
    """Six bands fixed before seeing any grades, starting at 0, 14k, 42k, 98k, 210k, 434k."""
    if type(chars) is not int or chars < 0:
        raise ValueError("Invalid decision input length")
    return min(5, (1 + chars // 14_000).bit_length() - 1)


def with_length_bands(blocks, input_lengths):
    """Keep the exact stratification keys used for the frozen design-8 validation."""
    result = []
    for block in blocks:
        groups = defaultdict(list)
        for uid in block.points:
            groups[length_band(input_lengths[uid])].append(uid)
        for band, ids in groups.items():
            result.append(Block(block.questions, (*block.actions, f"fee-{band}"), tuple(ids)))
    return result


def _point_mass(sizes, inverse, *, light=False):
    """Use the sum of all distinct question weights and a bounded length discount."""
    counts = Counter()
    for key, n in sizes.items():
        for q in key[0]:
            counts[q] += n * inverse[key]
    active = Counter(CHECKS[q]["dimension"] for q in counts)
    unit = min(inverse.values())
    power, conditional = (0.95, 1.25) if light else (1.0, 1.5)
    importance = {
        q: ((conditional if CHECKS[q]["conditional"] else 1.0)
            * (n / unit) ** -power * active[CHECKS[q]["dimension"]] ** -1)
        for q, n in counts.items()
    }
    # Round only the design priorities. Allocation, sampling and inverse weighting
    # use the actual rational inclusion probabilities computed from those integers.
    out = {}
    for key in sizes:
        actions = key[1] if len(key) > 1 else ()
        band = int(actions[-1][4:]) if actions and actions[-1].startswith("fee-") else 0
        mass = sum(importance[q] for q in key[0]) * (inverse[key] / unit) * 2 ** (-0.3 * band)
        out[key] = max(1, round(mass * 2 ** 46))
    return out


def select_points(frame, selected, blocks, seed, limit, *, strata=None, light=False):
    """Return conditional probabilities of selected points, using only drawn sessions."""
    _validate_limit(limit)
    cells = defaultdict(list)
    inverse = {}
    if any(not 0 < p <= 1 for p in selected.values()):
        raise ValueError("Expected positive first-stage probabilities at most one")
    scale = math.lcm(*(p.numerator for p in selected.values()))
    seen = set()
    expected = 0
    for sid, p1 in selected.items():
        session = frame[sid]
        factor = (scale // p1.numerator) * p1.denominator
        depth = (session.depth, p1 == 1)
        for block in blocks[sid]:
            if not block.questions or not block.points:
                raise ValueError("Expected a labelled, nonempty block")
            expected += len(block.points)
            seen.update(block.points)
            key = (block.questions, block.actions, session.client, session.month, depth, len(block.points))
            if key in inverse and inverse[key] != factor:
                raise ValueError("Inconsistent first-stage probabilities in a block")
            inverse[key] = factor
            cells[key].append((sid, block.points))
    if len(seen) != expected:
        raise ValueError("Duplicate decision across blocks")
    sizes = {k: len(members) * k[-1] for k, members in cells.items()}
    full = limit is None or len(seen) <= limit
    if full:
        p, quotas = dict.fromkeys(sizes, Fraction(1)), sizes
    else:
        p = _probabilities(sizes, _point_mass(sizes, inverse, light=light), limit)
        quotas = _quotas(sizes, p, ("decision", str(seed)))
    if strata is not None:
        for key in sorted(cells):
            questions, actions, client, month, depth, length = key
            strata.append({"cell": [list(questions), list(actions), client, month, *depth, length],
                           "population": sizes[key], "selected": quotas[key], "probability": float(p[key])})
    if full:
        return dict.fromkeys(sorted(seen), Fraction(1))
    result = {}
    cursor = defaultdict(Fraction)
    for key in sorted(cells):
        members = cells[key]
        count = len(members)
        base, extras = divmod(quotas[key], count)
        # Rotate the random order to spread different questions across
        # sessions. Offsets use planned counts only. Each member still has
        # equal odds of getting an extra seat, even if the sets overlap.
        group = key[2:5]
        if extras:
            members = sorted(members, key=lambda pair: _rank(("block-rank", str(seed), group, pair[0])))
            offset = int(cursor[group] * count) % count
            members = members[offset:] + members[:offset]
        if count > 1:
            cursor[group] += p[key] * key[-1]
        for i, (_, ids) in enumerate(members):
            take = base + (i < extras)
            if 0 < take < len(ids):
                ids = sorted(ids, key=lambda uid: _rank(("decision-rank", str(seed), uid)))
            result.update(dict.fromkeys(ids[:take], p[key]))
    if len(result) != limit:
        raise ArithmeticError("Incorrect decision sample size")
    return result
