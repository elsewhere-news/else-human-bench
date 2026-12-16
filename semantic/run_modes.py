"""Run labels describe an explicit budget, not achieved coverage."""
from .sampler import DEFAULT_MAX_SESSIONS, decision_limit

LIGHT_SESSIONS = 170
LIGHT_DECISIONS = 300
LABELS = {"standard": "标准评测", "light": "轻量评测", "full": "全量评测", "custom": "自定义评测"}


def matches_mode(mode, sessions, selected, unit, limit, *, version):
    if mode == "full":
        return unit == "work_arc" and sessions is None and limit is None
    if unit != "decision_point":
        return False
    if mode == "light":
        expected = (100, 100) if version == 7 else (LIGHT_SESSIONS, LIGHT_DECISIONS)
        return (sessions, limit) == expected
    return (mode == "standard" and sessions == DEFAULT_MAX_SESSIONS
            and selected is not None and limit == decision_limit(selected))
