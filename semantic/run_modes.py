"""Run labels describe an explicit budget, not achieved coverage."""
from .sampler import DEFAULT_MAX_SESSIONS, decision_limit

LIGHT_SESSIONS = 100
LIGHT_DECISIONS = 100
LABELS = {"standard": "标准评测", "light": "轻量评测", "full": "不限量全评", "custom": "自定义评测"}


def matches_mode(mode, sessions, selected, unit, limit):
    if mode == "full":
        return unit == "work_arc" and sessions is None and limit is None
    if unit != "decision_point":
        return False
    if mode == "light":
        return sessions == LIGHT_SESSIONS and limit == LIGHT_DECISIONS
    return (mode == "standard" and sessions == DEFAULT_MAX_SESSIONS
            and selected is not None and limit == decision_limit(selected))
