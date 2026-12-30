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
from .cost_model import expected_reviews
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
    quote = state["quote"]
    if quote.get("backend") == budget.GUI:
        context = quote.get("host_overhead_tokens")
        overhead = 12_000 if context is None else 2_200 + context
        # Each sampled total already includes the host context and tool calls.
        average = state.get("host_sample", {}).get("tokens_per_shard", 0)
        return max(round(overhead * pending + chars * .34), average * pending)
    overhead = 1_500 if quote["billing"] == "api" else 12_000
    return round(overhead * pending + chars * .34)


class BudgetPause(Exception):
    def __init__(self, event):
        self.event = event
        super().__init__("本次用量预计超出预检区间。已保留检查点，请先确认追加预算。")


def calibrate_host(folder, quote_id, sample_shards, sample_tokens, elapsed_seconds=None, run_id=None):
    """Project a whole-session sample from already dispatched, bound L2 shards."""
    from .dispatch import _active, _authorize
    from .subagent_bridge import _read_shards
    if (any(type(n) is not int or not 0 < n <= 2**53 - 1 for n in (sample_shards, sample_tokens))
            or elapsed_seconds is not None and (type(elapsed_seconds) not in (int, float)
                                                 or not 0 < elapsed_seconds <= 2**53 - 1)):
        raise ValueError("请提供有效的首批分片数、实测总 token 和可选的总用时。")
    folder = local.artifact(folder)
    # Same lock order as export/import. No model, host history or new dispatch.
    with budget.lock(folder, ".bridge.lock"), budget.lock(folder):
        manifest, _ = _active(folder, "l2")
        state = _authorize(folder, manifest, manifest)
        if not state:
            raise ValueError("请先确认本次宿主评测预算。")
        quote = state["quote"]
        if quote["id"] != quote_id:
            raise ValueError("请使用本次确认档位时的预检编号。")
        binding = manifest["binding"]
        shards = manifest["shards"]
        if (manifest.get("sampling_meta", {}).get("run_mode") != state["choice"]
                or run_id is not None and binding["run_id"] != run_id):
            raise ValueError("分片与已确认的预算或本次派发不匹配，请核对 L2 清单。")
        if sample_shards > len(shards):
            raise ValueError("样本数超过本次首派 L2 分片数。")
        first = {**manifest, "shards": shards[:sample_shards], "retry_shards": []}
        items, results, issues = _read_shards(first, root=folder, read_only=True)
        if any(key in items for retry in manifest.get("retry_shards", []) for key in retry["item_ids"]):
            raise ValueError("首批任务已补派，不能用被替换的回执校准预算。")
        if (issues or not items or items.keys() != results.keys()
                or not all(isinstance(value, dict) for value in results.values())):
            raise ValueError("清单前 N 片的回执缺失或绑定不符，无法用样本校准。请先核对派发进度。")

        sample = {"run_id": binding["run_id"], "sample_shards": sample_shards,
                  "sample_tokens": sample_tokens, "sample_seconds": elapsed_seconds}
        prior = state.get("host_sample")
        if prior:
            if any(prior[key] != value for key, value in sample.items()):
                raise ValueError("本次运行已校准，请勿用另一批用量覆盖首批样本。")
            return {**prior["update"], "status": "budget_update", "already_applied": True}

        plan = quote["options"][state["choice"]]
        parts = plan["components"]
        # Fit a conservative scenario to full child-session totals, never
        # interpret a first prompt or the sample average as pure overhead.
        mean = math.ceil(sample_tokens / sample_shards)
        reviews = expected_reviews(plan["sessions"], plan["readable_turns"])
        decisions = plan["l3_expected_requests"]
        left = len(shards) - sample_shards
        l2 = sample_tokens + left * max(mean, math.ceil(parts["l2"] / plan["l2_requests"]))
        other = parts["calibration"] + parts["report"] + max(parts["review"], mean * reviews)
        projected = l2 + other + max(parts["l3"], mean * decisions)
        ceiling = state.get("approved_high", plan["tokens"]["high"])
        notice = {
            "status": "budget_update", "stage": "host_sample", "sample_shards": sample_shards,
            "sample_tokens": sample_tokens, "tokens_per_shard": mean, "l2_shards": len(shards),
            "observed_tokens": sample_tokens, "observed_scope": "l2_sample",
            "projected_tokens": projected, "remaining_tokens_estimate": projected - sample_tokens,
            "previous_high": ceiling,
            "message_zh": "只实测了首批 L2 子会话。其余用量按样本与参考估算中较高者预留，"
                          "判分暂按每个决策点独立派发。合包、材料长度和重试都会影响结果。",
        }
        if elapsed_seconds is not None:
            lanes = min(quote["workers"], 12)
            waves = sum(math.ceil(n / lanes) for n in (left, reviews, decisions))
            notice["remaining_minutes_estimate"] = math.ceil(waves * elapsed_seconds / sample_shards / 60)
        pause = projected > ceiling
        state["host_sample"] = {**sample, "tokens_per_shard": mean,
                                "pre_l3_estimate": l2 + other, "update": notice.copy()}
        if pause:
            notice.update(status="needs_budget_confirmation", quote_id=secrets.token_hex(8),
                          proposed_high=math.ceil(projected * 1.3))
            state["revision"] = notice
        budget.save(folder / budget.FILE, state)
        budget.save(folder / "budget_update.json", notice)
        if pause:
            raise BudgetPause(notice)
        return notice


def revise(folder, state, pending, chars, *, observed=None, windows=None, elapsed=0, host_shards=None):
    """Do not export any L3 job if the new estimate exceeds the approved range."""
    quote = state["quote"]
    plan = quote["options"][state["choice"]]
    calls = pending if host_shards is None else host_shards
    remaining = estimate_remaining(state, calls, chars)
    sample = state.get("host_sample")
    prior = sample["pre_l3_estimate"] if sample else plan["tokens"]["reference"] - plan["components"]["l3"]
    spent = observed if observed is not None else prior
    projected = spent + remaining
    ceiling = state.get("approved_high", plan["tokens"]["high"])
    pause = bool(pending and projected > ceiling)
    notice = {"status": "needs_budget_confirmation" if pause else "budget_update",
              "pending_decisions": pending, "remaining_tokens_estimate": remaining,
              "observed_tokens": observed, "projected_tokens": projected,
              "elapsed_seconds": elapsed, "window_projection": windows or [],
              "remaining_minutes_estimate": math.ceil(calls / min(12, quote["workers"])) / 5}
    if host_shards is not None:
        notice["pending_shards"] = host_shards
    if sample:
        notice.update(sample_shards=sample["sample_shards"], sample_tokens=sample["sample_tokens"])
        if sample["sample_seconds"]:
            waves = math.ceil(calls / min(quote["workers"], 12))
            notice["remaining_minutes_estimate"] = math.ceil(waves * sample["sample_seconds"] / sample["sample_shards"] / 60)
    if windows:
        notice["quota_note_zh"] = "假设同期没有其他用量、缓存和模型构成相近，按本段实测变化估算剩余请求占整窗的百分点。"
    if pause:
        with budget.lock(folder):
            current = budget.require_active(folder)
            if current != state:
                raise ValueError("预算已变更。")
            notice.update(quote_id=secrets.token_hex(8), previous_high=ceiling, proposed_high=math.ceil(projected * 1.3))
            current["revision"] = notice
            budget.save(Path(folder) / budget.FILE, current)
    budget.save(Path(folder) / "budget_update.json", notice)
    if pause:
        raise BudgetPause(notice)
    return notice
