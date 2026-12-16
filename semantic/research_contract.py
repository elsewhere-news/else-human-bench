"""Validation shared with the official research receiver through a public schema."""
from __future__ import annotations

import json
import math
import re
from pathlib import Path
from typing import Any

from pipeline.redaction import redact_text

from .schemas import CHECKS, DIMENSIONS, EVENT_TYPES, LEGACY_CHECKS, LEGACY_EVENT_TYPES
from .scoring import (
    CAPTURE_DEGRADED_GAP_RATIO,
    DIM_MIN_NEFF,
    EXECUTION_DEGRADED_GAP_RATIO,
    GLOBAL_GRADUATION_N,
    credit_factor,
    dimension_estimate,
    execution_failure_ratios,
    kish_effective_n,
)

RESEARCH_SCHEMA_VERSION = "3.0"
CONSENT_VERSION = "research-v1"
RESEARCH_MAX_BYTES = 256 * 1024

_SCHEMA_PATH = Path(__file__).resolve().parents[1] / "docs" / "research-submission.schema.json"
_SCHEMA = json.loads(_SCHEMA_PATH.read_text(encoding="utf-8"))
_STDLIB_SCHEMA_KEYS = frozenset({
    "$schema", "$ref", "title", "description", "definitions", "type",
    "properties", "required", "additionalProperties", "enum", "minimum",
    "maximum", "pattern", "minLength", "maxLength", "maxItems", "uniqueItems", "items",
})
_HOST_LABELS = frozenset(_SCHEMA["definitions"]["publicHost"]["enum"])
_MODEL_LABEL = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
_MODEL_EFFORT = re.compile(r":effort=(none|minimal|low|medium|high|xhigh|max|ultra)$")
_MODEL_BACKEND = re.compile(r"^(?:codex_cli|claude_cli|openai_http|anthropic_http):")
_MODEL_PROVIDER = re.compile(r"^(?:openai|anthropic|google|deepseek|moonshotai|alibaba|qwen)/")
_MODEL_UUID = re.compile(r"[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}")
_OPAQUE_ID = re.compile(r"[a-f0-9]{32,64}")
_TIERS = ("strong", "basic", "fail")
_RETURNED_COUNTS = (*_TIERS, "excluded_model_only", "not_triggered_count")
_BEHAVIOR_COUNTS = (
    "actor_attribution_counts", "episode_stage_counts", "event_type_counts", "event_arc_counts",
)


def normalize_public_model(raw: Any) -> tuple[str | None, str | None]:
    """Remove known provider wrappers and collapse identifiers that may contain private data."""
    if not isinstance(raw, str) or not raw.strip():
        return None, None
    original = raw.strip()
    label = original.lower()
    suffix = _MODEL_EFFORT.search(label)
    effort = suffix[1] if suffix else None
    if suffix:
        label = label[:suffix.start()]
    label = _MODEL_PROVIDER.sub("", _MODEL_BACKEND.sub("", label))
    if label in ("", "unknown"):
        return None, effort
    if label in ("未能归属到具体模型", "unattributed"):
        return "unattributed", None
    if (
        not _MODEL_LABEL.fullmatch(label)
        or _MODEL_UUID.search(label)
        or _OPAQUE_ID.fullmatch(label)
        or redact_text(original) != original
        or redact_text(label) != label
    ):
        return "other", effort
    return label, effort


def public_label(value: Any, kind: str) -> str | None:
    """Publish a supported agent identifier or a normalized model identifier."""
    if kind == "model":
        return normalize_public_model(value)[0]
    if not isinstance(value, str) or not value.strip() or value.strip().lower() == "unknown":
        return None
    label = value.strip().lower()
    return label if label in _HOST_LABELS else "other"


def _validate_node(value: Any, schema: dict, path: str) -> None:
    """Validate the small, explicit draft-07 subset used by our pinned schema."""
    if set(schema) - _STDLIB_SCHEMA_KEYS:
        raise RuntimeError("Unsupported keyword in research submission schema")
    reference = schema.get("$ref")
    if reference:
        _validate_node(value, _SCHEMA["definitions"][reference.removeprefix("#/definitions/")], path)
        return
    kind = {
        type(None): "null", bool: "boolean", int: "integer", float: "number",
        str: "string", list: "array", dict: "object",
    }.get(type(value))
    if kind == "number" and value.is_integer():
        kind = "integer"
    expected = schema.get("type")
    if expected is not None:
        allowed = [expected] if isinstance(expected, str) else expected
        if kind not in allowed and not (kind == "integer" and "number" in allowed):
            raise ValueError(f"Invalid value type at {path}")
    if "enum" in schema and not any(
        value == item and (type(value) is type(item) or (kind in {"integer", "number"} and type(item) in (int, float)))
        for item in schema["enum"]
    ):
        raise ValueError(f"Unsupported value at {path}")
    if kind in {"integer", "number"}:
        if kind == "number" and not math.isfinite(value):
            raise ValueError(f"Non-finite number at {path}")
        if value < schema.get("minimum", -math.inf) or value > schema.get("maximum", math.inf):
            raise ValueError(f"Number outside range at {path}")
    elif kind == "string":
        if not schema.get("minLength", 0) <= len(value) <= schema.get("maxLength", math.inf):
            raise ValueError(f"Invalid string length at {path}")
        if "pattern" in schema and not re.fullmatch(schema["pattern"], value):
            raise ValueError(f"Invalid string format at {path}")
    elif kind == "object":
        properties = schema.get("properties", {})
        if schema.get("additionalProperties") is False and set(value) - properties.keys():
            raise ValueError(f"Undeclared field at {path}")
        if set(schema.get("required", ())) - value.keys():
            raise ValueError(f"Missing required field at {path}")
        for key, child in properties.items():
            if key in value:
                _validate_node(value[key], child, f"{path}.{key}")
    elif kind == "array":
        if len(value) > schema.get("maxItems", math.inf):
            raise ValueError(f"Too many entries at {path}")
        for item in value:
            _validate_node(item, schema["items"], f"{path}[]")
        if schema.get("uniqueItems") and any(item in value[:i] for i, item in enumerate(value)):
            raise ValueError(f"Duplicate entry at {path}")


def _ordered(values: tuple[int | None, ...], label: str) -> None:
    known = [value for value in values if value is not None]
    if known != sorted(known):
        raise ValueError(f"Inconsistent counts at {label}")


def _check_estimate(check: dict, path: str, *, strict_moments=False) -> tuple[int, tuple[float, float] | None]:
    pairs = [(check[tier], check[f"weighted_{tier}"]) for tier in _TIERS]
    n = sum(count for count, _ in pairs)
    q = check["weight_sq_sum"]
    if n == 0 and q is None and all(weight is None for _, weight in pairs):
        return n, None
    if any(weight is None or (count == 0) != (weight == 0) for count, weight in pairs):
        raise ValueError(f"Inconsistent weighted counts at {path}")
    strong, basic, fail = (float(weight) for _, weight in pairs)
    w = strong + basic + fail
    if n == 0:
        if w != 0 or q != 0:
            raise ValueError(f"Inconsistent weight moments at {path}.weight_sq_sum")
        return n, None
    if q is None or w < n - 1e-6 or not w * w / n - 1e-4 <= q <= w * w + 1e-4:
        raise ValueError(f"Inconsistent weight moments at {path}.weight_sq_sum")
    if strict_moments:
        # Each inverse inclusion weight is >= 1, within each tier as well as
        # overall. The minimum spreads mass evenly; the maximum puts every
        # excess unit on one observation per tier.
        nonempty = [(count, weight) for count, weight in pairs if count]
        if any(weight < count - 1e-6 for count, weight in nonempty):
            raise ValueError(f"Inconsistent tier weight at {path}")
        lower = math.fsum(weight * weight / count for count, weight in nonempty)
        upper = math.fsum((weight - count + 1) ** 2 + count - 1 for count, weight in nonempty)
        tol = max(1e-4, q * 1e-12)
        if not lower - tol <= q <= upper + tol:
            raise ValueError(f"Inconsistent tier moments at {path}.weight_sq_sum")
    return n, (kish_effective_n(w, q), (strong + 0.5 * basic) / w)


def _weighted_counts(raw: dict, weighted: dict, path: str) -> None:
    if raw.keys() != weighted.keys():
        raise ValueError(f"Inconsistent weighted count keys at {path}")
    for key, count in raw.items():
        weight = weighted[key]
        child = f"{path}.{key}"
        if isinstance(count, dict):
            _weighted_counts(count, weight, child)
        elif weight is None or (count == 0) != (weight == 0) or weight < count - 1e-6:
            raise ValueError(f"Inconsistent weighted counts at {child}")


def _check_event_support(code: str, check: dict, events: dict) -> None:
    """Each L2 event can yield at most one returned result per supported check."""
    rule = CHECKS[code]
    triggers = (rule["event_type"], *rule.get("also_triggered_by", ()))
    # Old inventories omit the new alternatives. L3 subsampling, merged
    # candidates and failures can reduce the number returned. Compare only
    # raw counts: L2 and L3 inverse weights use different probabilities.
    available = sum(int(events.get(event, 0)) for event in triggers)
    returned = sum(int(check[field]) for field in _RETURNED_COUNTS)
    if returned > available:
        raise ValueError(f"More results than triggering events at checks.{code}")


def _match_number(value: float | None, expected: float | None, tolerance: float, path: str) -> None:
    if expected is None:
        consistent = value is None
    else:
        consistent = value is not None and abs(value - expected) <= tolerance
    if not consistent:
        raise ValueError(f"Inconsistent value at {path}")


def _checked_ratio(numerator: int | None, denominator: int | None, reported: float | None, path: str) -> float:
    if numerator is None or denominator is None:
        return reported if reported is not None else 0.0
    _ordered((numerator, denominator), path)
    calculated = numerator / denominator if denominator else 0.0
    if reported is not None:
        _match_number(reported, calculated, 1e-9, path)
    return calculated


def _check_selection(selected, eligible, source: dict, field: str, path: str) -> None:
    """V7 budgets describe the draw before execution failures. Null means uncapped."""
    if field not in source:
        raise ValueError(f"Missing required field at {path}")
    limit = source[field]
    if selected is None or (limit is not None and selected > limit):
        raise ValueError(f"Inconsistent counts at {path}")
    if eligible is not None and selected != (eligible if limit is None else min(eligible, limit)):
        raise ValueError(f"Inconsistent counts at {path}")


def _coverage_gates(coverage: dict, sampling_design_version: int | None) -> tuple[bool, bool]:
    snapshot = coverage["full_snapshot_gap_stats"]
    evidence_ratio = coverage["evidence_gap_ratio"]
    if snapshot is not None:
        gap_ratio = _checked_ratio(snapshot["gap_turns"], snapshot["total_turns"], evidence_ratio,
                                   "coverage.full_snapshot_gap_stats")
    else:
        gap_ratio = _checked_ratio(coverage["unscorable_evidence_gap_turns"], coverage["total_turns"],
                                   evidence_ratio, "coverage.evidence_gap_ratio")

    sampling = coverage["sampling"]
    _ordered(tuple(sampling[name] for name in
                   ("completed_sessions", "sampled_sessions", "total_scorable_sessions")), "L2 sampling")
    episodes = sampling["episodes"]
    unit = episodes.get("unit")
    typed = sampling_design_version in (4, 5, 6, 7, 8)
    if unit is None and (typed or "limit" in episodes):
        raise ValueError("Missing required field at coverage.sampling.episodes.unit")
    if unit == "decision_point" and not typed:
        raise ValueError("Decision points require sampling design v4 or later at coverage.sampling.episodes.unit")
    if sampling_design_version in (7, 8):
        _check_selection(sampling["sampled_sessions"], sampling["total_scorable_sessions"],
                         sampling, "max_sessions", "coverage.sampling.max_sessions")
        _check_selection(episodes["selected_episodes"], episodes["eligible_episodes"],
                         episodes, "limit", "coverage.sampling.episodes.limit")
    elif "max_sessions" in sampling:
        raise ValueError("Unexpected field at coverage.sampling.max_sessions")
    if "run_mode" in sampling:
        from .run_modes import matches_mode
        if sampling_design_version not in (7, 8) or not matches_mode(
            sampling["run_mode"], sampling["max_sessions"], sampling["sampled_sessions"], unit, episodes["limit"],
            version=sampling_design_version,
        ):
            raise ValueError("Inconsistent mode at coverage.sampling.run_mode")
    _ordered(tuple(episodes[name] for name in
                   ("completed_episodes", "selected_episodes", "eligible_episodes")), "L3 sampling")
    _ordered((episodes["selected_episodes"], episodes.get("limit")), "coverage.sampling.episodes.limit")

    failure_ratios = execution_failure_ratios(sampling, coverage["execution"])
    capture_degraded = gap_ratio > CAPTURE_DEGRADED_GAP_RATIO
    execution_degraded = max(failure_ratios) > EXECUTION_DEGRADED_GAP_RATIO
    if coverage["capture_degraded"] != capture_degraded:
        raise ValueError("Inconsistent value at coverage.capture_degraded")
    if coverage["execution_degraded"] != execution_degraded:
        raise ValueError("Inconsistent value at coverage.execution_degraded")
    return capture_degraded, execution_degraded


def validate_research_submission(payload: Any) -> None:
    """Reproduce scoring from the transported moments, with content-free errors."""
    _validate_node(payload, _SCHEMA, "submission")
    profile = payload["capability_profile"]
    versions = payload["submission_meta"]["bench_versions"]
    split = versions["l3_rubric_version"] == "3.2"
    if versions.get("sampling_design_version") in (7, 8) and not split:
        raise ValueError("Sampling designs v7 and v8 require rubric 3.2 at submission_meta.bench_versions.l3_rubric_version")
    fixed_denominator = versions["scoring_version"] in ("4.0", "4.1")
    if split and versions["scoring_version"] != "4.1":
        raise ValueError("Inconsistent value at submission_meta.bench_versions.scoring_version")
    for key in ("l2_spec_version", "l3_rubric_version"):
        if ((versions[key] == "3.2") != split or
                (versions[key] in ("3.1", "3.2")) != fixed_denominator):
            raise ValueError(f"Inconsistent value at submission_meta.bench_versions.{key}")
    # The JSON envelope is shared across generations. The rubric determines the
    # *exact* set of counters. Neither dropping nor backdating a new field is OK.
    expected_checks = CHECKS.keys() if split else set(LEGACY_CHECKS)
    expected_events = set(EVENT_TYPES if split else LEGACY_EVENT_TYPES)
    if profile["checks"].keys() != expected_checks:
        raise ValueError("Inconsistent question inventory at capability_profile.checks")
    for group in ("event_type_counts", "event_arc_counts", "weighted_event_type_counts", "weighted_event_arc_counts"):
        if profile[group].keys() != expected_events:
            raise ValueError(f"Inconsistent event inventory at capability_profile.{group}")
    for group in _BEHAVIOR_COUNTS:
        weighted = f"weighted_{group}"
        _weighted_counts(profile[group], profile[weighted], weighted)
    for event, count in profile["event_arc_counts"].items():
        if count > profile["event_type_counts"][event]:
            raise ValueError(f"Inconsistent event and arc counts at event_arc_counts.{event}")

    capture_degraded, execution_degraded = _coverage_gates(profile["coverage"], versions.get("sampling_design_version"))
    checks = profile["checks"]
    credits = []
    blind_spots = []
    reliable_count = 0
    n_total = 0
    for dimension, meta in DIMENSIONS.items():
        estimates = []
        for code in meta["checks"]:
            if code not in expected_checks:
                continue
            n, estimate = _check_estimate(checks[code], f"checks.{code}", strict_moments=split)
            _check_event_support(code, checks[code], profile["event_type_counts"])
            n_total += n
            if estimate is not None:
                estimates.append(estimate)
        neff, score = dimension_estimate(estimates)
        observed = profile["dimensions"][dimension]
        path = f"dimensions.{dimension}"
        _match_number(observed["effective_n"], neff, 1e-3, f"{path}.effective_n")
        blind = observed["source_blind_spot"]
        if fixed_denominator and blind:
            raise ValueError(f"Inconsistent value at {path}.source_blind_spot")
        reliable = not blind and neff >= DIM_MIN_NEFF
        reliable_count += reliable
        _match_number(observed["raw_score_pct"], score * 100 if reliable else None, 0.02, f"{path}.raw_score_pct")
        credit = None
        if blind:
            blind_spots.append(dimension)
        else:
            credit = 0.0 if score is None else score * credit_factor(neff, versions["scoring_version"])
            credits.append(credit)
        _match_number(observed["credit_score_pct"], credit * 100 if credit is not None else None,
                      0 if fixed_denominator and credit == 0 else 0.02, f"{path}.credit_score_pct")

    composite = profile["composite"]
    final_score = None
    if capture_degraded:
        status = "capture_degraded_unscored"
    elif execution_degraded:
        status = "execution_degraded_unscored"
    elif n_total == 0 or not credits:
        status = "no_valid_checks"
    else:
        status = ("graduated" if reliable_count == len(DIMENSIONS) and n_total >= GLOBAL_GRADUATION_N
                  else "provisional_partial_coverage")
        final_score = sum(credits) / len(credits) * 100
    if composite["graduation_status"] != status:
        raise ValueError("Inconsistent value at composite.graduation_status")
    if composite["reliable_dimensions_count"] != reliable_count:
        raise ValueError("Inconsistent value at composite.reliable_dimensions_count")
    if sorted(composite["blind_spot_dimensions"]) != blind_spots:
        raise ValueError("Inconsistent value at composite.blind_spot_dimensions")
    _match_number(composite["final_score_pct"], final_score, 0.02, "composite.final_score_pct")
