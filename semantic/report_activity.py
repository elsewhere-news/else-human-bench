"""The personal report's activity section. Only observed history belongs here."""
from __future__ import annotations

from html import escape
import re


def _num(value, places=None):
    if value is None:
        return "—"
    if places is not None:
        return f"{value:,.{places}f}"
    return f"{value:,}"


def _month_label(month, cross_year):
    return escape(month) if cross_year else str(int(month[-2:])) + " 月"


def _lead(d, months, cross_year):
    if len(months) > 1:
        # Summarize peaks only when there is a unique leader. Entire sessions travel
        # with their opening month, even if the user kept working in a later month.
        def opening_month(row):
            year = escape(row["month"][:4]) + " 年 " if cross_year else ""
            return year + _month_label(row["month"], False)

        most = max(months, key=lambda m: m["sessions"])
        if sum(m["sessions"] == most["sessions"] for m in months) == 1:
            text = f'{opening_month(most)}开始的对话最多，共 {_num(most["sessions"])} 场。'
            if all(m["turns"] is not None for m in months):
                longest = max(months, key=lambda m: m["turns"])
                if longest is not most and sum(m["turns"] == longest["turns"] for m in months) == 1:
                    text += (f'在 {opening_month(longest)}开始的 {_num(longest["sessions"])} 场对话里，'
                             f'你发的消息最多，共 {_num(longest["turns"])} 条。')
            return text
    parts = []
    if d.get("sessions") is not None:
        parts.append(f'这段时间共记录到 {_num(d["sessions"])} 场对话')
    if d.get("turns") is not None:
        parts.append(f'你发了 {_num(d["turns"])} 条消息')
    return "，".join(parts) + "。" if parts else "这份记录缺少完整的会话统计。"


def _usage(d):
    if d.get("tokens") is None:
        return ""
    sentences = [f'历史会话共记录到 {_num(d["tokens"])} 个 Token。']
    if d.get("usd") is not None:
        sentences.append(f'能查到价格的部分按 API 公开价折合约 {_num(d["usd"], 2)} 美元。')
    if d.get("unpricedTokens"):
        sentences.append(f'有 {_num(d["unpricedTokens"])} 个 Token 未能定价。')
    return '<p class="minor">' + "".join(sentences) + '</p>'


def _month_chart(months, cross_year, actions):
    if not months or any(m.get("sampled") is None for m in months):
        return "", ""
    controls = ""
    if actions:
        controls = ('<div class="in"><div class="modes" role="group" aria-label="月度统计">'
                    '<button type="button" data-mode="actions" aria-pressed="true">改过的材料</button>'
                    '<button type="button" data-mode="month" aria-pressed="false">对话场次</button></div></div>')
    keys = "".join(
        f'<button type="button" data-month="{i}" aria-label="查看 {escape(m["month"])}，'
        f'共 {_num(m["sessions"])} 场，完成切分 {_num(m["sampled"])} 场"></button>'
        for i, m in enumerate(months))
    ticks = "".join(f'<span>{escape(m["month"] if cross_year else m["month"][-2:])}</span>' for m in months)
    minimum = len(months) * (54 if cross_year else 26)
    chart = f'''{controls}<div class="month-scroll" style="overflow-x:auto">
      <div class="wash" style="min-width:{minimum}px">
        <figure><img data-base="month" alt="每月开始的会话数，深色表示完成切分的会话">
        <div class="hit">{keys}</div></figure>
        <div class="months">{ticks}</div>
      </div></div>'''
    legend = '''<div class="live"><div id="mlegend"><div class="legend">
      <span><i style="--swatch:#373530"></i>完成切分</span>
      <span><i style="--swatch:#bab2a4"></i>其余会话</span></div></div>
      <div id="month-summary" aria-live="polite"></div></div>'''
    return chart, legend


def _facts(d):
    metrics = (("sessions", "场", "全部会话"), ("turns", "次", "你的发言"),
               ("avgSteps", "步", "每条消息对应的平均步数"), ("maxSteps", "步", "单次运行最多步数"))
    if all(d.get(field) is None for field, _, _ in metrics):
        return ""
    facts = []
    for field, unit, label in metrics:
        value = _num(d.get(field))
        suffix = f"<small>{unit}</small>" if d.get(field) is not None else ""
        # A long count should still fit one of the four columns on narrow screens.
        size = ' style="font-size:clamp(17px,3.2cqw,34px)"' if len(value) > 6 else ""
        facts.append(f'<div><b{size}>{value}{suffix}</b><span>{label}</span></div>')
    return '<div class="facts">' + "".join(facts) + '</div>'


def _materials(d, paints):
    counts = d.get("materials") or {}
    other = d.get("otherMaterials")
    total = sum(n for n in counts.values() if n is not None)
    keys = []
    for paint in paints:
        n = counts.get(paint["key"])
        if not n:
            continue
        color = paint["hex"] if re.fullmatch(r"#[0-9a-fA-F]{6}", paint["hex"]) else "#5C6068"
        share = f'{paint["weight"] * 100:.1f}'.removesuffix(".0")
        keys.append(f'<div class="key"><i style="background:{color}"></i>{escape(paint["zh"])}'
                    f'<b>{_num(n)} 场　{share}%</b></div>')
    if total:
        copy = "颜色按各类材料发生改动的会话数分配。同一场里改了多份同类材料，只记一次。"
        note = f'同一场里改过的文档和表格分别计数。图中各类合计 {_num(total)} 次。'
    elif other:
        copy = "记录中改过的材料都没有归入图中的六类，画面用灰色呈现。"
        note = ""
    elif not counts or any(n is None for n in counts.values()):
        copy = "记录不足，无法确认改过哪些材料。画面用灰色呈现。"
        note = ""
    else:
        copy = "在可读的记录中，没有观察到这六类材料的改动。画面用灰色呈现。"
        note = "读取过的材料不计入改动次数。"
    if other:
        note += f'另有 {_num(other)} 场会话涉及未归类材料，未计入配色。'
    bar = ""
    if paints:
        alt = "材料构成色带" if keys else "灰色表示没有可用于配色的材料统计"
        bar = f'<div class="palette"><img data-base="mat" alt="{alt}"></div>'
    key_html = '<div class="keys">' + "".join(keys) + '</div>' if keys else ""
    note_html = f'<div class="minor" style="margin-top:2.2cqw">{note}</div>' if note else ""
    return (f'<div class="shelf"><h3>改过哪些材料</h3><div>{copy}</div></div>'
            f'{bar}{key_html}{note_html}')


def _reuse(d):
    concurrent, maintained, reused = d.get("concurrent"), d.get("maintained"), d.get("reused")
    parts = []
    if concurrent is not None and concurrent >= 2:
        parts.append(f'并行工作时，通常有 {_num(concurrent)} 场会话同时执行任务。')
    if maintained:
        parts.append(f'记录显示，你和 AI 维护过 {_num(maintained)} 份可复用材料。')
    elif maintained == 0:
        parts.append("这批会话中没有观察到维护可复用材料的记录。")
    if reused:
        parts.append(f'有 {_num(reused)} 份材料后来在其他会话里被读取或调用过。')
    elif reused == 0 and maintained != 0:
        parts.append("未观察到其他会话再次读取或调用已保存材料的记录。")
    if not parts:
        return ""
    note = ("并行会话数按同时执行任务的时长取加权中位数。" if concurrent is not None and concurrent >= 2 else "")
    if reused:
        note += "是否由你主动选择复用方法，还要看当时的对话。"
    if note:
        parts.append(f'<p class="minor" style="margin-top:12px">{note}</p>')
    return ('<div class="shelf" style="margin-top:3.7cqw;padding-bottom:0"><h3>并行与复用</h3>'
            '<div>' + "".join(parts) + '</div></div>')


def _table(rows, *, by_month=False, cross_year=False):
    if not rows:
        return ""
    if by_month:
        heading, title = "月份", "逐月查看会话和判分记录"
        note = ("会话、发言、材料改动和判分都计入会话开始的月份。活跃天数按实际发言日期统计。"
                "题目均分按抽样权重计算，综合分还会按维度汇总。各月题型和任务不同，分差本身不能说明能力变化。")
    else:
        heading, title = "来源", "按 agent 查看"
        note = "来源编号只在本次报告中有效。题目均分按抽样权重计算。不同来源留下的记录和任务类型不同，无法据此给模型排名。"
    body = []
    for row in rows:
        label = _month_label(row["month"], cross_year) if by_month else escape(row["name"])
        body.append(f'<tr><td>{label}</td><td>{_num(row.get("sessions"))}</td><td>{_num(row.get("sampled"))}</td>'
                    f'<td>{_num(row.get("n"))}</td><td>{_num(row.get("score"), 1)}</td></tr>')
    return (f'<details><summary>{title}</summary><table><thead><tr><th>{heading}</th>'
            '<th>会话</th><th>切分</th><th>实测题数</th><th>题目均分</th></tr></thead>'
            f'<tbody>{"".join(body)}</tbody></table><p class="minor">{note}</p></details>')


def _history(d):
    rows = []
    if d.get("start") and d.get("end"):
        first, last = escape(d["start"][:7]), escape(d["end"][:7])
        span = first if first == last else f"{first} – {last}"
        rows.append(f'<tr><td>有记录的月份范围</td><td>{span}</td></tr>')
    # The price accumulator can contain two zero subtotals when no usage was observed.
    known = d.get("tokens") is not None
    if known:
        for key, label in (("tokens", "已记录的 Token"), ("pricedTokens", "能定价的 Token"),
                           ("unpricedTokens", "未能定价的 Token")):
            if d.get(key) is not None:
                rows.append(f'<tr><td>{label}</td><td><div class="kpi-val">{_num(d[key])}</div></td></tr>')
    if not rows:
        return ""
    note = "这里只统计历史会话。" if known else "历史会话中没有可用的 Token 用量记录。"
    if known and d.get("usd") is not None:
        note += "金额按公开价估算，订阅实付金额请以账单为准。"
    if d.get("avgSteps") is not None or d.get("maxSteps") is not None:
        note += "步数只统计执行记录完整的运行，包括确认执行了零步的运行。"
    return ('<details><summary>查看历史用量</summary><table><tbody>' + "".join(rows)
            + f'</tbody></table><p class="minor">{note}</p></details>')


def render_activity(d: dict) -> str:
    """Render the activity section using only the aggregate report view."""
    months = d.get("months") or []
    paints = d.get("paints") or []
    cross_year = len({m["month"][:4] for m in months}) > 1
    actions = (d.get("monthlyMaterials", True) and any(p["key"] != "pure_chat" for p in paints)
               and all(m.get("materials") for m in months))
    chart, legend = _month_chart(months, cross_year, actions)
    heading = "使用记录"
    if d.get("days") is not None:
        heading = f'<span class="days">{_num(d["days"])}</span> 天<span class="daymark">有对话记录的日子</span>'
    return f'''<section id="activity"><div class="in">
      <div class="opening"><h2>{heading}</h2><div><p class="prose">{_lead(d, months, cross_year)}</p>
      {_usage(d)}</div></div></div>
      {chart}
      <div class="in">{legend}{_facts(d)}{_materials(d, paints)}{_reuse(d)}
      {_table(months, by_month=True, cross_year=cross_year)}{_table(d.get("byagent"))}{_history(d)}
      </div></section>'''
