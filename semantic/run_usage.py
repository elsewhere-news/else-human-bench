"""Atomic local subtotals across process restarts, including failed attempts."""
from __future__ import annotations

from contextlib import contextmanager
import json
import math
import secrets
from pathlib import Path
import threading
import time

from pipeline import local_paths as local
from . import budget
from .llm_client import summarize_usage
from .quota import read_meter, window_cost

FILE = "run_usage.json"
STAGES = ("canary", "l2", "review", "l3", "report")


def load(folder, state):
    """Return just the private meter for this quote, never for a previous run."""
    try:
        with local.open_read(local.artifact(Path(folder) / FILE), "rb", limit=256*1024) as file:
            data = json.load(file)
    except FileNotFoundError:
        return None
    if not isinstance(data, dict) or data.get("quote_hash") != state["quote_hash"] or data.get("mode") != state["choice"]:
        raise ValueError("用量文件与当前评测不匹配，请保留本机结果并检查评测目录。")
    return data


def _combine(stages):
    return summarize_usage([stages[k] for k in STAGES])


class RunUsage:
    """Own one process invocation. The surrounding lock serializes retries."""
    def __init__(self, folder, state, *, report=False):
        self.folder = Path(folder)
        self.state = state
        self.lock = threading.Lock()
        self.initial = time.monotonic()
        self.data = load(folder, state) or {
            "quote_hash": state["quote_hash"], "mode": state["choice"], "starts": 0,
            "elapsed_seconds": 0, "stages": {k: summarize_usage([]) for k in STAGES},
            "meter_incomplete": False,
        }
        if self.data.get("running"):
            self.data["meter_incomplete"] = True
        self.data["running"] = True
        self.previous = self.data["elapsed_seconds"]
        self.start_tokens = _combine(self.data["stages"])["observed_tokens"]["total_tokens"] or 0
        if not report:
            self.data["starts"] += 1
        self.read_quota = state["quote"]["read_quota"] and not report
        self.salt = state["quote"]["id"]
        self.before, self.account = read_meter(self.salt) if self.read_quota else ([], None)
        self.models = None
        self.completed = False
        self._flush()

    def _flush(self):
        self.data["elapsed_seconds"] = round(self.previous + time.monotonic() - self.initial, 2)
        self.data["combined"] = _combine(self.data["stages"])
        budget.save(self.folder / FILE, self.data)

    def observer(self, stage):
        def record(tokens, chars):
            with self.lock:
                meter = self.data["stages"][stage]
                meter["attempts"] += 1
                meter["attempts_with_usage"] += int(bool(tokens))
                for k, value in tokens.items():
                    meter["observations"][k] += 1
                    meter["observed_tokens"][k] = (meter["observed_tokens"][k] or 0) + value
                self.data.setdefault("request_chars", {}).setdefault(stage, 0)
                self.data["request_chars"][stage] += chars
                try:
                    self._flush()
                except (ValueError, OSError):
                    # Never replay a billable request because its local meter failed.
                    self.data["meter_incomplete"] = True
        return record

    def checkpoint(self, pending, chars):
        self._flush()
        combined = self.data["combined"]
        observed = combined["observed_tokens"]["total_tokens"] if combined["attempts"] else 0
        quota, account = read_meter(self.salt) if self.read_quota else ([], None)
        remaining = estimate_remaining(self.state, pending, chars)
        projection = []
        if (self.account and self.account == account and self.models and len(set(self.models)) == 1
                and observed and combined["observations"]["total_tokens"] >= .95 * combined["attempts"]):
            projection = window_cost(self.before, quota, observed - self.start_tokens, remaining)
        return revise(self.folder, self.state, pending, chars, observed=observed,
                      windows=projection, elapsed=self.data["elapsed_seconds"])

    def summary(self):
        self._flush()
        # Explicit projection, never send meter or subscription metadata to L4.
        return {k: self.data[k] for k in ("combined", "starts", "meter_incomplete", "elapsed_seconds")}

    def finish(self):
        self.data["running"] = False
        if self.read_quota and self.data["starts"] == 1 and self.completed and self.account and self.models:
            after, account = read_meter(self.salt)
            row = self.data["combined"]
            tokens = row["observed_tokens"]["total_tokens"]
            if (account == self.account and tokens and tokens >= 100_000 and
                    row["observations"]["total_tokens"] >= .95 * row["attempts"]):
                self.data["quota_sample"] = {"before": self.before, "after": after,
                    "ended_at": int(time.time()), "observed_tokens": tokens,
                    "match": account, "models": budget._hash(self.models)}
        self._flush()


@contextmanager
def recording(folder, state, *, report=False):
    with budget.lock(folder, ".execution.lock"):
        # An earlier invocation may have paused while this process waited.
        current = budget.require_active(folder)
        if current != state:
            raise ValueError("当前评测预算已变更，请核对后重试。")
        meter = RunUsage(folder, state, report=report)
        try:
            yield meter
        finally:
            meter.finish()


def estimate_remaining(state, pending, chars):
    """Reprice the actual outstanding decision prompts, independently of the original sample cap."""
    overhead = 1_500 if state["quote"]["billing"] == "api" else 12_000
    return round(overhead * pending + chars * .34)


class BudgetPause(Exception):
    def __init__(self, event):
        self.event = event
        super().__init__("本次用量预计超出预检区间。已保留检查点，请先确认追加预算。")


def revise(folder, state, pending, chars, *, observed=None, windows=None, elapsed=0):
    """Do not export any L3 job if the new estimate exceeds the approved range."""
    quote = state["quote"]
    plan = quote["options"][state["choice"]]
    remaining = estimate_remaining(state, pending, chars)
    spent = observed if observed is not None else plan["tokens"]["reference"] - plan["components"]["l3"]
    projected = spent + remaining
    ceiling = state.get("approved_high", plan["tokens"]["high"])
    pause = bool(pending and projected > ceiling)
    notice = {"status": "needs_budget_confirmation" if pause else "budget_update",
              "pending_decisions": pending, "remaining_tokens_estimate": remaining,
              "observed_tokens": observed, "projected_tokens": projected,
              "elapsed_seconds": elapsed, "window_projection": windows or [],
              "remaining_minutes_estimate": math.ceil(pending / min(12, quote["workers"])) / 5}
    if windows:
        notice["quota_note_zh"] = "假设同期没有其他用量、缓存和模型构成相近，按本段实测变化估算剩余请求占整窗的百分点。"
    if pause:
        with budget.lock(folder):
            current = budget.read(folder)
            if current["quote_hash"] != state["quote_hash"]:
                raise ValueError("预算已变更。")
            notice.update(quote_id=secrets.token_hex(8), previous_high=ceiling, proposed_high=math.ceil(projected * 1.3))
            current["revision"] = notice
            budget.save(Path(folder) / budget.FILE, current)
    budget.save(Path(folder) / "budget_update.json", notice)
    if pause:
        raise BudgetPause(notice)
    return notice
