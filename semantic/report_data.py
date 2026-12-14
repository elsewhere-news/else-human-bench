"""Aggregate-only data for the offline report. No reads from source logs or model calls."""
from __future__ import annotations

from collections import defaultdict
from datetime import date
import math
import re
from zoneinfo import ZoneInfoNotFoundError

from metrics.activity import DOMAIN_EXTENSIONS, breadth
from metrics.facts import instant
from metrics.m_layer import DOMAIN_LABELS
from metrics.usage import observed
from pipeline.timezone_data import load_timezone
from pipeline.validate import agent_labels

from .schemas import CHECKS, DIMENSIONS, EXCLUDED_ATTRIBUTIONS, VERDICT_POINTS, normalize_target
from .scoring import CHECK_CAP_NEFF

_BANDS = ("strong", "basic", "fail")
_MATERIALS = tuple(DOMAIN_EXTENSIONS)


def _number(*values):
    """Never copy free text from the snapshot into the report payload."""
    return next((v for v in values if type(v) in (int, float) and math.isfinite(v) and v >= 0), None)


def _version(text):
    return text if isinstance(text, str) and re.fullmatch(r"[0-9]+(?:\.[0-9]+){1,2}", text) else None


def _date(text):
    try:
        return date.fromisoformat(text).isoformat()
    except (ValueError, TypeError):
        return None


def _local_date(timestamp, tz):
    if not tz or not isinstance(timestamp, str):
        return None
    try:
        when = instant(timestamp)
        return when.astimezone(tz).date() if when else None
    except (ValueError, OverflowError):
        return None


def _total(values):
    known = [x for x in values if x is not None]
    return sum(known) if known else None


def project_session(session: dict) -> dict:
    """Reduce each verified canonical row while loading it. Session keys stay internal."""
    turns = session["turns"]
    # M1 prefers the native session total; otherwise count turn and unallocated usage once.
    usage = session.get("usage")
    records = [usage] if observed(usage) else [*(t.get("usage") for t in turns), session.get("unallocated_usage")]
    total = _total(_number(r.get("total_tokens")) for r in records if observed(r))
    # M3 counts distinct material categories per session, including remote objects.
    material = None
    if all(isinstance(t.get("steps"), list) for t in turns):
        material = breadth([session], home=None)["material_session_counts"]
    return {
        "client": session["client"], "session_id": session["session_id"],
        "started_at": session.get("started_at"), "turns": len(turns), "tokens": total,
        "timestamps": tuple(t["timestamp"] for t in turns if t.get("timestamp")),
        "materials": material,
    }


def _profile(report):
    """Reconstruct tier proportions with the same capped question weights as scoring."""
    def counts(row):
        return {"n": _number(row.get("n")), "neff": _number(row.get("effective_n")),
                "sessions": _number(row.get("contributing_sessions")),
                **{band: _number(row.get(band)) for band in _BANDS}}

    def shares(values):
        total = math.fsum(values)
        return [v / total for v in values] if total else [0.0] * 3

    checks = {}
    for code in CHECKS:
        row = report.get("checks", {}).get(code)
        if row is None:  # Historical combined D4 has no D4-C2.
            continue
        weights = [_number(row.get("weighted_" + key), row.get(key)) for key in _BANDS]
        checks[code] = {**counts(row), "score": _number(row.get("score_pct")),
                        "weighted": shares(weights) if None not in weights else [0.0] * 3}

    dims = {}
    for dim, spec in DIMENSIONS.items():
        row = report.get("dimensions", {}).get(dim, {})
        tiers = [0.0] * 3
        for code in spec["checks"]:
            check = checks.get(code)
            if not check or not check["n"]:
                continue
            mass = min(check["neff"] if check["neff"] is not None else check["n"], CHECK_CAP_NEFF)
            for i, fraction in enumerate(check["weighted"]):
                tiers[i] += mass * fraction
        dims[dim] = {
            **counts(row), "score": _number(row.get("raw_score_pct")),
            "credit": _number(row.get("credit_score_pct")), "weighted": shares(tiers),
            "blind": row.get("source_blind_spot") is True,
        }
    direction = bool(checks.get("D4-C1", {}).get("n"))
    delegation = bool(checks.get("D4-C2", {}).get("n"))
    if "D4-C2" not in checks:
        dims["D4"]["scope"] = "legacy"
    else:
        dims["D4"]["scope"] = ("both" if direction and delegation else "direction" if direction
                               else "delegation" if delegation else None)
    return dims, checks


def _coverage(report):
    cov = report.get("coverage") or {}
    sampling = report.get("sampling") or {}
    episodes = sampling.get("episodes") or {}
    execution = cov.get("execution") or {}
    requested = _number(execution.get("l2_requested_sessions"), sampling.get("sampled_sessions"))
    sessions = _number(cov.get("sessions_evaluated"), execution.get("l2_completed_sessions"),
                       sampling.get("completed_sessions"))
    selected = _number(execution.get("l3_selected_episodes"), episodes.get("selected_episodes"))
    completed = _number(execution.get("l3_completed_episodes"), episodes.get("completed_episodes"))

    def failed(key, expected, done):
        diff = expected - done if expected is not None and done is not None else None
        return _number(execution.get(key), diff)

    return {
        "sessions": sessions, "requested": requested, "l2Failed": failed("l2_failed_sessions", requested, sessions),
        "unit": "decision_point" if episodes.get("unit") == "decision_point" else "work_arc",
        "eligible": _number(episodes.get("eligible_episodes")), "selected": selected, "completed": completed,
        "failed": failed("l3_failed_episodes", selected, completed),
        "n": _number(report.get("composite", {}).get("total_valid_checks")),
        "excluded": _number(cov.get("excluded_model_only_checks")),
        "turns": _number(cov.get("total_turns")), "unscorable": _number(cov.get("unscorable_evidence_gap_turns")),
        "inputLimit": _number(cov.get("input_limit_turns")), "filtered": sampling.get("filtered_run") is True,
        "captureDegraded": cov.get("capture_degraded") is True,
        "executionDegraded": cov.get("execution_degraded") is True,
    }


def _judgements(records, checks):
    """Group observed judgements, not coverage-adjusted composites, by source session."""
    by_key = defaultdict(list)
    for session in records:
        key = tuple(session["session_key"])
        for episode in session.get("episodes") or []:
            weight = _number(episode.get("inclusion_weight", 1))
            if not weight:
                continue
            # Match the attribution and within-episode deduplication in aggregate_scores.
            unique = {}
            for item in episode.get("checks") or []:
                cid = item.get("check_id")
                if cid not in checks or item.get("actor_attribution") in EXCLUDED_ATTRIBUTIONS:
                    continue
                verdict = item.get("verdict")
                points = VERDICT_POINTS.get("STRONG" if verdict == "PASS" else verdict)
                if points is None:
                    continue
                ident = cid, item.get("candidate_id") or normalize_target(str(item.get("target") or ""))
                unique[ident] = min(points, unique.get(ident, points))
            by_key[key].extend((weight, value) for value in unique.values())
    return by_key


def _breakdowns(data, checks, materials, coverage):
    sessions = {}
    monthly = defaultdict(list)
    clients = defaultdict(list)
    active = defaultdict(set)
    try:
        timezone = load_timezone(data.get("timezone") or "Asia/Shanghai")
    except (ZoneInfoNotFoundError, ValueError):
        timezone = None  # Preserve totals if a historical snapshot's zone is unavailable.
    for row in data.get("sessions") or ():
        s = project_session(row) if isinstance(row.get("turns"), list) else row
        key = (s["client"], s["session_id"])
        sessions[key] = s
        clients[key[0]].append(key)
        start = _local_date(s.get("started_at"), timezone)
        if start:
            monthly[start.isoformat()[:7]].append(key)
        # As in M1, a cross-month session can contribute active days to both months.
        for timestamp in s.get("timestamps", ()):
            day = _local_date(timestamp, timezone)
            if day:
                active[day.isoformat()[:7]].add(day)

    sampled = {tuple(s["session_key"]) for s in data.get("l2") or ()}
    scored = _judgements(data.get("l3") or (), checks)
    if not sessions:
        for key in sorted(sampled | scored.keys()):
            clients[key[0]].append(key)
    labels = agent_labels(clients)
    have_sample = len(sampled) == coverage["sessions"] and (not sessions or sampled.issubset(sessions))
    have_checks = sum(map(len, scored.values())) == coverage["n"] and (not sessions or scored.keys() <= sessions.keys())

    def group(keys):
        results = [obs for key in keys for obs in scored.get(key, ())]
        denominator = math.fsum(w for w, _ in results)
        points = math.fsum(w * value for w, value in results)
        return {
            "sessions": len(keys) if sessions else None,
            "sampled": sum(key in sampled for key in keys) if have_sample else None,
            "turns": sum(sessions[key]["turns"] for key in keys) if sessions else None,
            "tokens": _total(sessions[key]["tokens"] for key in keys) if sessions else None,
            "n": len(results) if have_checks else None,
            "score": round(100 * points / denominator, 1) if have_checks and denominator else None,
        }

    agents = [{"name": labels[client], **group(keys)} for client, keys in sorted(clients.items())]
    # Without trusted start dates or a complete join, a month chart would present partial totals.
    if (not sessions or sum(map(len, monthly.values())) != len(sessions)
            or not sampled.issubset(sessions) or not scored.keys() <= sessions.keys()):
        return agents, [], False

    months = []
    known = all(s.get("materials") is not None for s in sessions.values())
    for month in sorted(monthly.keys() | active.keys()):
        keys = monthly[month]
        counts = {k: sum(sessions[key]["materials"][k] for key in keys) for k in _MATERIALS} if known else None
        months.append({"month": month, **group(keys), "days": len(active[month]) if active[month] else None,
                       "materials": counts})
    # A redacted path or a historical classifier can change the category. Only show a
    # monthly split if all six reproduced totals agree with the original M3 results.
    consistent = known and all(sum(m["materials"][k] for m in months) == materials[k] for k in _MATERIALS)
    if not consistent:
        for month in months:
            month["materials"] = None
    return agents, months, consistent


def build_report_data(data: dict) -> dict:
    """Build an allowlisted, serializable report. Source identities and excerpts stay local."""
    report = data["report"]
    card = data.get("card") or report.get("m_layer_context") or {}
    m1, m2, m3, m4, m5 = (card.get(k) or {} for k in ("使用规模", "指令与执行", "项目与文件", "并行工作", "积累与复用"))
    raw_m1 = data.get("rawM1") or {}
    raw_usage = (raw_m1.get("token_usage") or {}).get("total") or {}
    dims, checks = _profile(report)
    coverage = _coverage(report)
    raw = data.get("materials") or {}
    labels = m3.get("各类材料发生修改的会话数") or {}
    material = {k: _number(raw.get(k), labels.get(v)) for k, v in DOMAIN_LABELS.items()}
    unknown_tools = _number((m1.get("工具使用会话数") or {}).get("记录不足"),
                            (raw_m1.get("tool_use") or {}).get("sessions_unknown"))
    if not any(material.values()) and (unknown_tools or data.get("unlocatedWrites")):
        material = dict.fromkeys(material)
    other = material.pop("other")
    agents, months, consistent = _breakdowns(data, checks, material, coverage)

    span = m1.get("实际观测首末日期") or raw_m1.get("active_span") or []
    first, last = map(_date, span) if isinstance(span, (list, tuple)) and len(span) == 2 else (None, None)
    sampling = report.get("sampling") or {}
    return {
        "score": _number(report.get("composite", {}).get("final_score_pct")), "date": date.today().isoformat(),
        "scoringVersion": _version(report.get("scoring_version")), "rubricVersion": _version(report.get("l3_rubric_version")),
        "samplingVersion": _number(sampling.get("sampling_design_version")),
        "start": first, "end": last,
        "days": _number(m1.get("活跃天数"), raw_m1.get("active_days"), card.get("active_days")),
        "sessions": _number(m1.get("与助手的会话数"), (raw_m1.get("session_counts") or {}).get("all_human_sessions_count"),
                            card.get("sessions_total"), sampling.get("total_snapshot_sessions"),
                            _total(a["sessions"] for a in agents)),
        "turns": _number(m1.get("人类发言轮数"), raw_m1.get("total_human_turns"), card.get("human_turns_total"),
                         _total(a["turns"] for a in agents)),
        "tokens": _number(m1.get("已记录的总 Token"), raw_usage.get("total_tokens"), _total(a["tokens"] for a in agents)),
        "pricedTokens": _number(m1.get("已定价的原生 Token"), raw_usage.get("priced_tokens")),
        "unpricedTokens": _number(m1.get("未定价的原生 Token"), raw_usage.get("unpriced_tokens")),
        "usd": _number(m1.get("已定价部分估算金额（美元）"), raw_m1.get("priced_subtotal_usd"), card.get("priced_subtotal_usd")),
        "avgSteps": _number(m2.get("完整运行的每条真人输入平均步数")),
        "maxSteps": _number(m2.get("完整运行的最多步数")),
        "concurrent": _number(m4.get("并行时通常同时执行的会话数")),
        "maintained": _number(m5.get("维护的独立材料数")), "reused": _number(m5.get("后来被其他会话读取或调用的独立材料数")),
        "materials": material, "otherMaterials": other, "monthlyMaterials": consistent,
        "coverage": coverage, "dims": dims, "checks": checks, "months": months, "byagent": agents,
    }
