"""Optional read-only subscription meter. Never converts API prices into allowance."""
from __future__ import annotations

import hashlib
import json
import math
import queue
import subprocess
import threading
import time

from .llm_client import _find_binary, subscription_cli_env


def windows(reply, *, now=None):
    """Keep only time, duration and the rounded percentage in the Codex bucket."""
    if not isinstance(reply, dict):
        return []
    now = time.time() if now is None else now
    buckets = reply.get("rateLimitsByLimitId")
    row = buckets.get("codex") if isinstance(buckets, dict) and buckets else reply.get("rateLimits")
    if not isinstance(row, dict) or row.get("limitId") not in (None, "codex"):
        return []
    result = []
    for name in ("primary", "secondary"):
        obj = row.get(name)
        if not isinstance(obj, dict):
            continue
        duration, used, reset = (obj.get(k) for k in ("windowDurationMins", "usedPercent", "resetsAt"))
        if (type(duration) is not int or not 0 < duration <= 525600 or type(reset) is not int
                or not now < reset <= now + duration * 60 + 600
                or type(used) not in (int, float) or not 0 <= used <= 100):
            continue
        result.append({"minutes": duration, "remaining_pct": round(100 - used, 2), "reset_at": reset})
    return result


def account_match(reply, salt):
    """A per-run comparison key only. Never return the account object or a stable user ID."""
    account = reply.get("account") if isinstance(reply, dict) else None
    if not isinstance(account, dict) or account.get("type") != "chatgpt":
        return None
    email = account.get("email")
    plan = account.get("planType")
    if (not isinstance(email, str) or not email.strip() or not isinstance(plan, str)
            or plan not in ("free", "go", "plus", "pro")):
        return None
    return hashlib.pbkdf2_hmac("sha256", (email.strip().casefold() + ":" + plan).encode(),
                               salt.encode(), 120_000).hex()


def read_meter(salt=None):
    """No new model turn. A missing, expired or unsupported meter is just unknown."""
    try:
        binary = _find_binary("codex")
        if not binary:
            return [], None
        requests = [
            {"method": "initialize", "id": 1, "params": {"clientInfo": {"name": "bench", "version": "1"}}},
            {"method": "initialized"},
            {"method": "account/rateLimits/read", "id": 2},
        ]
        if salt:
            requests.insert(-1, {"method": "account/read", "id": 3, "params": {"refreshToken": False}})
        match = None
        # Closing stdin with communicate() can shut the server down before
        # the asynchronous read completes. Wait for both numbered responses.
        with subprocess.Popen([binary, "app-server"], env=subscription_cli_env(),
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              encoding="utf-8", errors="replace") as proc:
            replies = queue.Queue()

            def receive():
                try:
                    for line in proc.stdout:
                        try:
                            row = json.loads(line)
                        except ValueError:
                            continue
                        if isinstance(row, dict) and row.get("id") in (1, 2, 3):
                            replies.put(row)
                finally:
                    replies.put({})

            reader = threading.Thread(target=receive, daemon=True)
            reader.start()
            limit = time.monotonic() + 8
            try:
                for request in requests:
                    proc.stdin.write(json.dumps(request) + "\n")
                    proc.stdin.flush()
                    if "id" not in request:
                        continue
                    row = replies.get(timeout=max(0, limit - time.monotonic()))
                    if row.get("id") != request["id"] or row.get("error"):
                        return [], None
                    if row["id"] == 3:
                        match = account_match(row.get("result"), salt)
                    if row["id"] == 2:
                        return windows(row.get("result")), match
            finally:
                proc.terminate()
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
                reader.join(timeout=1)
    except (OSError, ValueError, subprocess.SubprocessError, queue.Empty):
        pass
    return [], None


def window_cost(before, after, observed, remaining, *, now=None):
    """Conditional forecast from this run only, assuming no concurrent spending.

    Use native meter movement after a sufficiently large sample and same
    unexpired period. Refuse to extrapolate a zero, stale or reset reading.
    The denominator for the result is the *entire* window, not its balance.
    """
    now = time.time() if now is None else now
    rows = []
    if observed < 100_000 or remaining <= 0:
        return rows
    for entry in before:
        current = next((e for e in after if (e["minutes"], e["reset_at"]) ==
                        (entry["minutes"], entry["reset_at"])), None)
        if not current or current["reset_at"] <= now or current["remaining_pct"] <= 0:
            continue
        delta = entry["remaining_pct"] - current["remaining_pct"]
        if delta < 3:
            continue
        estimate = delta * remaining / observed
        if math.isfinite(estimate):
            rows.append({**current, "observed_delta_pp": round(delta, 2),
                         "additional_window_pp": round(estimate, 1)})
    return rows


def reference_projection(pair, current, tokens, *, now=None):
    """Matched local run, with an explicit assertion of no concurrent use."""
    now = time.time() if now is None else now
    try:
        when, total = pair["ended_at"], pair["observed_tokens"]
        if not (0 <= now - when <= 30 * 86400 and total >= 100_000):
            return []
        priced = window_cost(pair["before"], pair["after"], total, tokens["reference"], now=when)
        rows = []
        for past in priced:
            matching = [w for w in current if w["minutes"] == past["minutes"] and w["reset_at"] > now]
            if len(matching) != 1:
                continue
            delta = past["observed_delta_pp"]
            rows.append({"minutes": past["minutes"],
                         "low_pp": round((delta - 1) * tokens["low"] / total, 1),
                         "reference_pp": past["additional_window_pp"],
                         "high_pp": round((delta + 1) * tokens["high"] / total, 1)})
        return rows
    except (ValueError, TypeError, KeyError, OverflowError):
        return []
