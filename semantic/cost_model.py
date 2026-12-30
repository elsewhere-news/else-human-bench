"""Planning estimates in native token units, not a quota or a billing guarantee."""
from __future__ import annotations

import math
from datetime import datetime
from urllib.parse import urlsplit

from .l2_segmenter import batch_prompts, pack_l2_work_units, plan_l2_windows
from .llm_client import codex_request_text
from .run_modes import LABELS

# Reference profile, see docs/RUN_BUDGET.md. No per-user data ships here.
# Character count includes instructions, evidence, overlaps and wrapper.
CALIBRATION = 450_000
REPORT_ALLOWANCE = 20_000


def _l2_inputs(views, batch):
    units = pack_l2_work_units(views) if batch else [[v] for v in views]
    for unit in units:
        if len(unit) > 1:
            system, prompt = batch_prompts(unit)
            yield [len(codex_request_text(system, prompt))], sum(len(v.turns) for v in unit)
            continue
        runs = plan_l2_windows(unit[0])
        chunks = [item for r in runs if r["kind"] == "windows" for item in r["windows"]]
        yield [w["request_chars"] for w in chunks], len({i for w in chunks for i in w["indices"]})


def expected_reviews(sessions, turns):
    return min(turns, math.ceil(sessions * .22 + turns * .005))


def estimate(views, *, points, workers, batch, probe=True, api=False, host_overhead=None):
    """Forecast before any events have been inferred. A cap is not a call count."""
    sizes = list(_l2_inputs(views, batch))
    lengths = [n for group, _ in sizes for n in group]
    calls = len(lengths)
    turns = sum(n for _, n in sizes)
    longest = max((len(group) for group, _ in sizes), default=0)
    # The CLI injects its own worker instructions. An explicit HTTP request
    # has only the schema and the caller's instructions. Other hosts use a
    # labelled reference workload until receipts are available.
    # A measured host context replaces the CLI allowance. Keep the bare
    # request framing and completion reserves, independently of who bills it.
    context = host_overhead or 0
    bare = api or host_overhead is not None
    overhead = 1_200 + context if bare else 13_500
    l2 = round(sum(overhead + .31 * n for n in lengths) + 100 * turns)
    review_calls = expected_reviews(len(views), turns)
    review = review_calls * (6_000 + context if bare else 15_000)
    decisions = min(points if points is not None else turns, math.ceil(turns * .55))
    # Most points cover a few turns. Limit the effect of long transcripts on
    # the central estimate, leave ample room in the upper scenario.
    avg = sum(lengths) / max(1, turns)
    per_point = round((2_200 + context if bare else 12_000) + min(80_000, 1.8 * avg))
    l3 = decisions * per_point
    probe_tokens = (150_000 if api else CALIBRATION + 2 * context) if probe else 0
    report = REPORT_ALLOWANCE + context
    subtotal = l2 + review + l3
    center = probe_tokens + subtotal + report
    # Cached probes can cost zero; the upper scenario allows extra attempts.
    low = math.floor(.65 * (l2 + review) + .45 * l3)
    high = math.ceil(1.65 * (l2 + review) + 1.85 * l3 + 2 * probe_tokens + report)
    # Parallelism reduces wall time between sessions but windows within a
    # session are sequential. 12 is the fastest reference profile we have.
    lanes = min(12, workers)
    stage_seconds = (max(math.ceil(calls / lanes), longest) * 25
                     + math.ceil(review_calls / lanes) * 20 + math.ceil(decisions / lanes) * 12)
    preparation = 60 + 1.5 * len(views) + (120 if probe else 0)
    mins = (stage_seconds + preparation) / 60
    return {
        "sessions": len(views), "readable_turns": turns, "l2_requests": calls,
        "l2_input_chars": sum(lengths), "longest_session_requests": longest,
        "l3_expected_requests": decisions, "l3_decision_limit": points,
        "components": {"l2": l2, "review": review, "l3": l3, "calibration": probe_tokens,
                       "report": report},
        "tokens": {"low": low, "reference": center, "high": high},
        "minutes": {"low": max(1, math.floor(mins * .65)), "reference": math.ceil(mins),
                    "high": math.ceil(mins * 1.9)},
    }


def api_scenario(backend, models, base_url, tokens):
    """Show a cost scenario only for a positively identified provider and model."""
    if backend != "openai_http" or not base_url:
        return None
    url = urlsplit(base_url)
    if (url.scheme != "https" or url.netloc != "api.deepseek.com" or url.query or url.fragment
            or url.path.rstrip("/") not in ("", "/v1") or not models
            or any(m not in ("deepseek-flash", "deepseek-v4-flash") for m in models)):
        return None
    # Reference split only, not a price ceiling. Keep peak/off-peak separate.
    cost = tokens / 1_000_000 * (.875 + .10 * .02 + .025 * 4)
    return {"as_of": "2026-12-16", "currency": "CNY", "off_peak": round(cost, 2),
            "peak": round(cost * 2, 2), "source": "https://api-docs.deepseek.com/zh-cn/quick_start/pricing/",
            "assumed_cached_pct": 10, "assumed_output_pct": 2.5}


def _amount(n):
    return f"{n / 10000:.1f} 万" if n >= 10_000 else f"{n:,}"


def _window(minutes):
    if minutes % 1440 == 0:
        return f"{minutes // 1440} 天"
    if minutes % 60 == 0:
        return f"{minutes // 60} 小时"
    return f"{minutes} 分钟"


def preview_text(quote):
    lines = []
    if quote["backend"] == "host_subagent":
        lines.append({
            "api": "宿主按 API 用量计费。启动子会话可能产生额外费用。",
            "subscription": "宿主使用订阅，模型请求会消耗订阅额度。",
            "unknown": "无法确认宿主的计费方式，子会话可能按 API 用量收费。请先核对宿主配置。",
        }[quote["billing"]])
        context = quote.get("host_overhead_tokens")
        lines.append("每个子会话都可能重新加载工作区文档、工具说明和技能。" + (
            "当前用量只按订阅 CLI 估算，实际用量和耗时可能高出数倍。"
            if context is None else f"已按每个新子会话 {_amount(context)} token 的固定上下文估算。"))
        lines.append("建议确认预算后先跑一片，用整个子会话的实测总量校准，再批量派发。"
                     "没有宿主用量时，系统无法自动发现实际超支。")
    for mode, item in quote["options"].items():
        budget = item["tokens"]
        t = item["minutes"]
        cap = item["l3_decision_limit"]
        scope = f"最多判 {cap} 个决策点" if cap else (
            f"最多评 {item['arc_limit']} 个工作弧" if item.get("arc_limit") else "不限判分点")
        label = LABELS[mode] + ("（推荐）" if mode == "standard" else "")
        lines.append(f"{label} · {item['sessions']} 场，{scope}。"
                     f"参考用量 {_amount(budget['reference'])} token"
                     f"（约 {_amount(budget['low'])} 至 {_amount(budget['high'])}），"
                     f"约 {t['low']}–{t['high']} 分钟。")
        if mode == "light":
            lines.append("轻量沿用相同的 13 题和计分规则，优先估计总分。五维与单题结果仅供参考，样本不足也会影响总分。")
        elif mode == "full":
            lines.append("对选定范围内的可读会话和可评点全部评测，可能消耗大量 token 和时间。")
        for sample in item.get("window_estimates", []):
            lines.append(f"按本机同账号、同模型上次用量，预计占{_window(sample['minutes'])}整窗约"
                         f" {sample['low_pp']}–{sample['high_pp']} 个百分点。缓存和同期其他使用会影响估计。")
        if item.get("api_price"):
            api = item["api_price"]
            lines.append(f"按 {api['as_of']} DeepSeek Flash 公开价格，假设总量中缓存占 10%、输出占 2.5%，"
                         f"空闲时约 ¥{api['off_peak']:.2f}，高峰约 ¥{api['peak']:.2f}。实际可能更高。")
    standard = quote["options"].get("standard")
    light = quote["options"].get("light")
    if (standard and light and standard["sessions"] == light["sessions"]
            and standard["readable_turns"] <= light["l3_decision_limit"]):
        lines.append("这批记录较少，三档预计覆盖相同，轻量可能不会节省用量。")
    if quote["backend"] in ("openai_http", "anthropic_http"):
        lines.append("已指定按量计费 API。实际费用取决于服务、缓存、推理输出和重试。")
    elif quote["backend"] != "host_subagent":
        for window in quote["windows"]:
            reset = datetime.fromtimestamp(window["reset_at"]).astimezone().strftime("%m-%d %H:%M %Z")
            lines.append(f"{_window(window['minutes'])}窗口剩余 {window['remaining_pct']:g}%，{reset} 重置。")
        if not any(row.get("window_estimates") for row in quote["options"].values()):
            lines.append("暂无可核验的本次订阅扣额比例。")
    lines.append("用量和耗时按历史请求粗估，含冷启动与报告预留。采用本地订阅 CLI 的参考速度，模型、重试及限流会影响结果。")
    lines.append("请选择" + "、".join([*(LABELS[k] for k in quote["options"]), "只看本地使用统计"]) +
                 "。只看统计会停止评测，不发模型请求、不回传。")
    return "\n".join(lines)
