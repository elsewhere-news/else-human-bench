"""Self-contained personal report. Only the selected excerpts enter the document."""
from __future__ import annotations

import base64
from functools import lru_cache
from html import escape
import json
from pathlib import Path

from pipeline.redaction import redact_text
from .report_activity import render_activity
from .report_data import build_report_data
from .scoring import (
    ACTION_LABELS, action_notes, coverage_credit_description, credit_factor,
    dimension_credit_description, dimension_status_description, graduation_description,
    sampling_description, sampling_design_label,
)

ASSETS = Path(__file__).with_name("report_assets")
BENCH = "https://elsewhere.news/bench"
NAMES = {"D1": "意图与上下文表达", "D2": "批判追问与纠偏", "D3": "核验与反馈",
         "D4": "决策与授权", "D5": "积累与复用"}
SUBJECTS = {
    "D1-C1": ("目标", "说明目标和完成标准"), "D1-C2": ("前提", "补充只有你知道的前提"),
    "D1-C3": ("限制", "提前交代限制与边界"), "D2-C1": ("追问", "追问影响结论的假设"),
    "D2-C2": ("报障", "说明故障与预期的差异"), "D2-C3": ("纠偏", "发现跑偏后调整方向"),
    "D3-C1": ("核验", "设计检查与核验交付"), "D3-C2": ("反馈", "提出具体的修改意见"),
    "D3-C3": ("影响", "核查连带影响"), "D4-C1": ("取舍", "作出关键取舍"),
    "D4-C2": ("授权", "安排授权和监督"), "D5-C1": ("复用", "设计、调整与复用方法"),
    "D5-C2": ("接续", "在另一场对话里接续工作"),
}
PALETTE = {
    "backend_code": ("后端代码", "代码", "#1a3892"), "frontend_ui": ("前端界面", "界面", "#ce3424"),
    "docs_content": ("文档内容", "文档", "#e2a81c"), "config_scripts": ("配置脚本", "配置", "#2a803e"),
    "data_tables": ("数据表格", "数据", "#128a92"), "media_design": ("媒体设计", "视觉", "#9c2e76"),
}
TIERS = ('<div class="legend"><span><i style="--swatch:#2b2926"></i>高阶</span>'
         '<span><i style="--swatch:#9a958c"></i>基础</span><span><i style="--swatch:#d6d0c5"></i>未达要求</span></div>')


def _paints(materials):
    total = sum(materials.get(k) or 0 for k in PALETTE)
    if not total:
        return [dict(key="pure_chat", zh="纯对话", shortZh="对话", hex="#5c6068", weight=1)]
    colors = [dict(key=k, zh=name, shortZh=short, hex=color, weight=materials[k] / total)
              for k, (name, short, color) in PALETTE.items() if materials.get(k)]
    return sorted(colors, key=lambda p: -p["weight"])


def _number(n, decimals=None):
    if n is None:
        return "—"
    return f"{n:,.{decimals}f}" if decimals is not None else f"{n:,}"


def _shown_n(value, version):
    """Do not round a partial sample up to a publication threshold."""
    if value is not None:
        if value < 8 and round(value, 1) >= 8:
            return "不足 8"
        if version == "4.1" and credit_factor(value, version) < 1 and round(value, 1) >= 5:
            return "不足 5"
    return _number(value, 1)


def _link(filename, css, label):
    svg = (ASSETS / filename).read_text(encoding="utf-8")
    return (f'<a class="{css}" aria-label="{label} · 打开项目主页" href="{BENCH}" '
            f'target="_blank" rel="noopener noreferrer" referrerpolicy="no-referrer">{svg[svg.index("<svg"):]}</a>')


def _strip(d):
    return '<div class="paint-key" aria-hidden="true">' + "".join(
        f'<i style="background:{p["hex"]};flex:{p["weight"]}"></i>' for p in d["paints"]) + "</div>"


def _ratio(v):
    if not v["n"] or v["blind"]:
        return '<span class="bars blind" aria-label="没有可展示的样本"></span>'
    fraction = min(1, (v["neff"] or 0) / 8)
    bars = "".join(f'<i style="width:{w * fraction * 100:.4f}%"></i>' for w in v["weighted"])
    return f'<span class="bars" aria-label="加权判定分布">{bars}</span>'


def _head(d, rep, title, reviews):
    comp, cov = rep["composite"], d["coverage"]
    score = d["score"]
    big = ('<span class="big-score">未评分</span>' if score is None else
           f'<em>{score:.1f}</em> / 100')
    intro = ("五维均有得分" if comp["graduation_status"] == "graduated" else
             "样本进度折算综合分" if score is not None else "综合分暂缺")
    from .run_modes import LABELS
    mode = (rep.get("sampling") or {}).get("run_mode")
    label = LABELS.get(mode)
    if label:
        intro = label + " · " + intro
    dates = ' — '.join(t.replace('-', '.') for t in (d["start"], d["end"]) if t)
    rows = []
    for key, v in d["dims"].items():
        neff = v["neff"] or 0
        cap = 4 if d["scoringVersion"] == "4.1" and credit_factor(neff) < 1 else 7
        progress = f'{min(cap, max(1, round(neff)))}/8' if v["n"] and not v["blind"] else "—"
        shown = _number(v["score"], 1) if v["score"] is not None else progress
        cls = 'provisional' if v["score"] is None else ''
        rows.append(f'<a href="#{key}" class="dim-link"><span>{key}</span><span class="label">{NAMES[key]}</span>'
                    f'{_ratio(v)}<b class="{cls}">{shown}</b></a>')
    links = [('activity', '使用记录'), ('dimensions', '五项能力')]
    if reviews:
        links.append(('moments', '失分分析'))
    links.append(('method', '评测说明'))
    menu = "".join(f'<a href="#{k}">{v}</a>' for k, v in links)
    notices = []
    if mode == "light":
        notices.append("轻量评测优先估计总分，五维与单题结果仅供参考。样本不足也会影响总分。")
    elif mode == "custom":
        notices.append("本次使用自定义抽样，结果不进入官网的群体图表。")
    if cov["filtered"]:
        notices.append("分数只代表选定范围。使用记录和配色取自整个观察期。")
    if score is None:
        notices.append(escape(graduation_description(comp)))
    if any(v["score"] is None for v in d["dims"].values()):
        notices.append("单项中带 /8 的数字表示样本进度。横线表示未测到，0 表示实测为零。")
    if cov["l2Failed"] or cov["failed"] or cov["inputLimit"]:
        notices.append("本次评测有未完成的部分，详见评测说明。")
    if reviews:
        notices.append("报告含对话摘录，请留在本机。")
    note = f'<p class="minor in cover-note">{"".join(notices)}</p>' if notices else ''
    return f"""<header id="profile">
      <div class="cover"><picture><img data-base="head" alt="依据个人协作记录绘制的画面"></picture>
        {_link('bench.svg', 'wordmark', 'else human bench')}<span class="when">{d['date'].replace('-', '.')}</span>
      </div>
      <div class="overview in"><div class="big">{big}</div>
        <div class="intro"><h1>{escape(title)}</h1><p>{dates}</p><p>{intro}</p></div>
        <div class="dl">{''.join(rows)}</div></div>
      <div class="over-note in"><span>切分 {_number(cov['sessions'])} 场会话　实测 {_number(cov['n'])} 题</span>{TIERS}</div>
      {note}{_strip(d)}</header>
      <nav aria-label="报告目录"><a href="#profile" aria-label="返回报告开头">else human bench</a><div>{menu}</div></nav>"""


def _opening(title, copy, mark):
    return (f'<div class="opening"><h2>{title}<img data-base="{mark}" class="flourish" alt=""></h2>'
            f'<p class="prose">{escape(copy)}</p></div>')


def _subject(code, d):
    if code == "D4-C1" and "D4-C2" not in d["checks"]:
        return "方向取舍与授权（历史题目）"
    return SUBJECTS[code][1]


def _chapter(d, rep, key, reviews):
    v = d["dims"][key]
    selected = {cid: c for cid, c in d["checks"].items() if cid.startswith(key + "-")}
    n = v["n"] or 0
    available = v["score"] is not None
    grade = (f'<span class="number">{v["score"]:.1f}</span>' if available else
             '<span class="uncertain">' + ('样本不足' if n else '未测到') + '</span>')
    title = f'<h3><span class="dim-num">{key}</span>{NAMES[key]}</h3>'
    rows, counts = [], []
    for cid, c in selected.items():
        times = f'{c["n"]} 次' if c["n"] else '未测到'
        rows.append(f'<div class="question"><span>{_subject(cid, d)}</span><span class="meta">{times}</span>'
                    f'<b>{_number(c["score"], 1)}</b></div>')
        bands = "".join(f'<td>{_number(c[b] if c["n"] else None)}</td>' for b in ("strong", "basic", "fail"))
        counts.append(f'<tr><td>{SUBJECTS[cid][0]}</td><td>{_number(c["sessions"])}</td>{bands}</tr>')
    details = (f'<details class="qdetail"><summary>判分明细</summary><table><thead><tr><th>题目</th>'
               f'<th>会话</th><th>高阶</th><th>基础</th><th>未达要求</th></tr></thead><tbody>{"".join(counts)}</tbody></table>'
               '<p class="minor">各档按实际次数统计，得分另按抽中概率加权。</p></details>') if n else ''
    questions = f'<div class="questions">{"".join(rows)}{details}</div>'
    scope = {"direction": "只测到方向取舍，尚未测到授权与监督。", "delegation": "只测到授权与监督，尚未测到方向取舍。",
             "legacy": "这是合并考察方向取舍和授权的历史版本。"}
    observed = [(cid, c) for cid, c in selected.items() if c["n"]]
    if not observed:
        note = "记录里没有足够依据判断这一项。"
    elif key == "D4" and v.get("scope") in scope:
        note = scope[v["scope"]]
    else:
        def describe(pair):
            cid, c = pair
            if not c["strong"]:
                return f'「{_subject(cid, d)}」共测了 {c["n"]} 次，基础档 {c["basic"]} 次，未达要求 {c["fail"]} 次。'
            return f'「{_subject(cid, d)}」的 {c["n"]} 次判定中，有 {c["strong"]} 次达到高阶。'
        note = describe(max(observed, key=lambda x: x[1]["n"]))
        focused = next((r for r in reviews if r["code"].startswith(key + "-")), None)
        if focused and len(observed) > 1:
            count = selected[focused["code"]]
            note = (f'「{_subject(focused["code"], d)}」共测了 {count["n"]} 次。'
                    f'其中 {count["basic"]} 次达到基础要求，{count["fail"]} 次未达要求。')
    if rep["composite"]["final_score_pct"] is not None and n and not available:
        note += dimension_credit_description(rep["dimensions"][key], d["scoringVersion"]) + "。"
    links = " ".join(f'<a class="see" data-scene="{i}" href="#moments">查看{SUBJECTS[r["code"]][0]}失分原因 ↗</a>'
                     for i, r in enumerate(reviews) if r["code"].startswith(key + "-"))
    stats = (f'<p class="met">来自 {_number(v["sessions"])} 场会话　实测 {n} 题　有效样本量 {_shown_n(v["neff"], d["scoringVersion"])}</p>'
             if n else "")
    prose = f'<p class="note">{escape(note)} {links}</p>{stats}'
    copy = f'<div class="copy">{title}{prose}</div>'
    grade = f'<div class="grade">{grade}</div>'
    plate = f'<picture class="plate"><img data-base="{key}" alt=""></picture>'
    if not available or not v["score"]:
        kind, block = "bare", f'<div class="in baregrid">{grade}{copy}{questions}</div>'
    elif key == "D1":
        kind, block = "lead", f'{plate}<div class="in leadbody">{grade}{copy}{questions}</div>'
    elif key in ("D2", "D3") and all(d["dims"][i]["score"] for i in ("D2", "D3")):
        kind = "twin"
        block = f'<div class="scenery">{plate}{grade}</div><div class="text">{copy}{questions}</div>'
    elif key == "D5":
        kind = "closing"
        block = f'<div class="head5 in">{grade}{title}</div>{plate}<div class="in closebody"><div>{prose}</div>{questions}</div>'
    else:
        kind = "aside"
        block = f'<div class="edge">{plate}</div><div class="text">{grade}{copy}{questions}</div>'
    return f'<article id="{key}" class="chapter {kind}">{block}</article>'


def _dimensions(d, report, reviews):
    valid = [(code, row) for code, row in d["checks"].items() if row["n"]]
    available = sum(v["score"] is not None for v in d["dims"].values())
    intro = f'五项中有 {available} 项能单独显示成绩。' if available else '五项都还没有足够的样本单独显示成绩。'
    intro += f'本次测到了 {len(d["checks"])} 道题中的 {len(valid)} 道。'
    if available == 5 and valid:
        leading = max(valid, key=lambda x: x[1]["n"])
        intro = (f'这次测到了 {len(valid)} 道题。实测次数最多的是「{_subject(leading[0], d)}」，'
                 f'共 {leading[1]["n"]} 次，来自 {_number(leading[1]["sessions"])} 场会话。')
    gallery = ""
    if valid:
        keys = "".join(f'<button type="button" data-check="{cid}" style="flex:{v["n"]}" '
                       f'aria-label="{_subject(cid, d)}，实测 {v["n"]} 次"></button>' for cid, v in valid)
        gallery = f"""<div class="in panorama"><details id="all-questions"><summary>查看 {len(valid)} 道题的判定分布</summary>
          <div class="roll"><div class="hint"><span class="minor">每列一道题，宽度表示实测次数。</span>{TIERS}</div>
          <figure><img data-base="roll" alt="实测判定次数按档位分布"><div class="roll-button">{keys}</div></figure>
          <div class="read" aria-live="polite" id="readout"></div></div></details></div>"""
    sections = {k: _chapter(d, report, k, reviews) for k in NAMES}
    pair = sections["D2"] + sections["D3"]
    if all(d["dims"][i]["score"] for i in ("D2", "D3")):
        pair = '<div class="diptych">' + pair + '</div>'
    return (f'<section id="dimensions"><div class="in">{_opening("五项能力", intro, "items")}</div>'
            f'{sections["D1"]}{pair}{sections["D4"]}{sections["D5"]}{gallery}</section>')


def _moments(d, reviews):
    if not reviews:
        return ""
    tabs, body = [], []
    for i, row in enumerate(reviews):
        code, tier = row["code"], row["tier"]
        check = d["checks"][code]
        label = "基础" if tier == "BASIC" else "未达要求"
        dim = code.split("-")[0]
        title = _subject(code, d)
        mark = ("mark", "edit", "replace")[i]
        tabs.append(f'<button data-turn="{i}" aria-pressed="{str(i==0).lower()}" aria-controls="story-{i}" '
                    f'aria-label="{title}">{i+1:02}</button>')
        suggestion = row.get("suggestion")
        action = (f'<div class="try"><h3>下次可以试试</h3><p>「{escape(suggestion)}」</p></div>'
                  if suggestion else "")
        hidden = " hidden" if i else ""
        body.append(f"""<article id="story-{i}" class="story"{hidden}>
          <div class="citation"><img data-base="{mark}" alt=""><blockquote>「{escape(row['quote'])}」</blockquote></div>
          <div class="margin"><div><p class="verdict">{SUBJECTS[code][0]}　/　{label}</p>
          <a href="#{dim}">{NAMES[dim]} ↗</a></div>
          <div><p class="reason">{escape(row['reason'])}</p><p class="minor tally">这道题共测了 {check['n']} 次，
          其中 {check[tier.lower()]} 次{("评为基础档" if tier == "BASIC" else "未达要求")}。</p></div></div>{action}</article>""")
    return (f'<section id="moments" class="in"><div class="folio-head"><h2>失分分析</h2>'
            f'<div class="pick" role="group" aria-label="选择失分案例">{"".join(tabs)}</div></div>{"".join(body)}</section>')


def _method(d, report, reviews, totals=None):
    cov, comp = d["coverage"], report["composite"]
    route = report.get("routing") or {}
    scoring = d["scoringVersion"]
    samples = sampling_description(report)
    if not samples:
        samples = f'本次完成 {_number(cov["sessions"])} 场会话的切分，得到 {_number(cov["n"])} 次有效判定。'
    model = "　".join(str(m) for m in (report.get("judge_model"), route.get("execution_mode"),
                                       route.get("calibration_status")) if m)
    rows = []
    for key, v in d["dims"].items():
        raw = report["dimensions"][key]
        status = (dimension_status_description(raw, scoring) if v["score"] is None
                  else f'{v["score"]:.1f}%')
        credit = dimension_credit_description(raw, scoring) if d["score"] is not None else ""
        rows.append(f'<tr><td>{key}</td><td><span class="dim-score">{escape(status)}</span></td>'
                    f'<td>{_shown_n(v["neff"], scoring)}</td><td>{escape(credit or "—")}</td></tr>')
    usage = (report.get("performance") or {}).get("token_usage", {}).get("combined") or {}
    cost = ""
    if usage:
        got = (usage.get("observations") or {}).get("total_tokens")
        tokens = (usage.get("observed_tokens") or {}).get("total_tokens")
        cost = (f'<p class="minor">校准、切分和判分共尝试 {_number(usage.get("attempts"))} 次，'
                f'其中 {_number(got)} 次有用量回执，已知小计为 {_number(tokens)} Token。'
                '这项统计不含报告撰写，无法换算订阅余额。</p>')
    if totals:
        row = totals["combined"]
        attempts = _number(row["attempts"])
        got = _number(row["observations"]["total_tokens"])
        count = _number(row["observed_tokens"]["total_tokens"])
        note = "有中断或未能保存用量的情况。" if totals.get("meter_incomplete") else ""
        cost = (f'<p class="minor">评测和补跑累计 {attempts} 次请求，其中 {got} 次有用量回执，'
                f'已知小计为 {count} Token。{note}含已记录的校准和报告分析，不含本机扫描。'
                '这项统计无法直接换算订阅余额。</p>')
    measured = (f'综合分 {d["score"]:.2f}。' if d["score"] is not None else
                "综合分暂缺。" + escape(graduation_description(comp)))
    evidence = ""
    if report.get("action_evidence"):
        actions = []
        for k, (cid, name) in ACTION_LABELS.items():
            item = report["action_evidence"].get(k)
            if item:
                numbers = "".join(f'<td>{_number(item.get(f))}</td>' for f in
                                  ("eligible", "selected", "n", "sessions", "strong", "basic", "fail"))
                actions.append(f'<tr><td>{cid}</td><td>{name}</td>{numbers}</tr>')
        audit = "".join(f'<p class="minor">{escape(n)}</p>' for n in action_notes(report))
        evidence = f"""<details><summary>具体选择的证据</summary><p class="minor">各题内的分项计数，不另加分。</p>
          <div class="table-scroll"><table><thead><tr><th>题号</th><th>选择</th><th>可评</th><th>抽中</th>
          <th>实测</th><th>会话</th><th>高阶</th><th>基础</th><th>未达要求</th></tr></thead>
          <tbody>{''.join(actions)}</tbody></table></div>{audit}</details>"""
    if reviews:
        review_note = ("模型根据失分片段补充了简短说明。建议仅供参考，不参与计分。" if any(
            x.get("suggestion") for x in reviews) else "失分分析沿用判分时的简短理由。")
    elif cov["n"] and not any(c["basic"] or c["fail"] for c in d["checks"].values()):
        review_note = "本组题目中暂无基础或失败判定。"
    else:
        review_note = "没有可核对并安全引用的失分片段。"
    if d["paints"][0]["key"] == "pure_chat":
        colors = "没有足够的材料分类记录，画面使用矿石灰。"
    else:
        colors = "各类材料在多少场会话里被修改过，决定了画里各种颜料的比例。"
    painting = ("封面的着色面积大致反映综合分。各幅画的倾斜、聚散、裁切、色块数量和大小反差分别受到五项成绩的影响。"
                if d["score"] is not None else "本次没有综合分，封面保留底色。")
    summary = f'本次完成 {_number(cov["sessions"])} 场会话的切分，共计入 {_number(cov["n"])} 次有效判定。'
    if cov["selected"] is not None and cov["completed"] is not None:
        unit = "决策点" if cov["unit"] == "decision_point" else "工作弧"
        summary += f'选中的 {cov["selected"]} 个{unit}里，{cov["completed"]} 个完成了判分。'
    return f"""<section id="method" class="in bottom">
      {_opening("评测说明", summary, "method")}
      <div class="shelf"><h3>分数怎样算</h3><div>
      <p>每次判定按高阶、基础、未达要求分别记 1、0.5、0 分。按抽中概率加权后，再合成每一维的成绩。</p>
      <p class="minor">{measured}{escape(coverage_credit_description(report))}</p>
      <details><summary>查看各维度的计分与覆盖</summary>
      <div class="table-scroll"><table><thead><tr><th>维度</th><th>成绩或进度</th><th>有效样本量</th><th>折算说明</th></tr></thead>
      <tbody>{''.join(rows)}</tbody></table></div>
      <p class="minor">有效样本量计入抽样权重的差异，所以可能有小数。它不能代表独立任务数。</p>
      </details></div></div>
      <div class="shelf"><h3>能说明什么</h3><div>
      <p>只看你作决定时已有的证据。模型后来交付的成果、用量和工具调用次数都不计分。这些分数适合个人复盘，尚不能据此做跨人排名。</p>
      <p class="minor">实测 {_number(cov['n'])} 题。另有 {_number(cov['excluded'])} 次由模型独立完成的动作没有计分。
      缺少可读材料 {_number(cov['unscorable'])} 轮。{review_note}</p>{cost}
      <p class="minor">判分与校准　{escape(redact_text(model)) or '未记录'}</p></div></div>
      <details><summary>抽样和执行范围</summary><p>{escape(samples)}</p></details>
      {evidence}
      <details class="colophon"><summary>关于这幅画</summary><div><p>{colors}{painting}</p></div></details>
      <p class="minor versions">判题 {d['rubricVersion'] or '未记录'}　计分 {scoring or '未记录'}　{sampling_design_label(report)}</p>
      </section>"""


def _asset(path):
    return base64.b64encode((ASSETS / path).read_bytes()).decode("ascii")


@lru_cache(maxsize=1)
def _styles():
    fonts = [("Jost", "Jost-Regular", 400), ("Jost", "Jost-Medium", 500),
             ("ScriptNumber", "NothingYouCouldDo-Regular", 400), ("ScriptDate", "ReenieBeanie-Regular", 400)]
    css = (ASSETS / "report.css").read_text(encoding="utf-8").replace("@@linen@@", "data:image/jpeg;base64," + _asset("paper.jpg"))
    faces = "".join(f"@font-face{{font-family:{family};font-weight:{weight};src:url(data:font/ttf;base64,"
                    f"{_asset('fonts/'+file+'.ttf')}) format('truetype');font-display:swap}}\n"
                    for family, file, weight in fonts)
    licenses = "\n".join(f.read_text(encoding="utf-8") for f in sorted((ASSETS / "fonts").glob("*-OFL.txt")))
    return "/*" + licenses.replace("*/", "* /") + "*/\n" + faces + css


def _draw_data(d):
    # The graphics code has no use for the user's messages, identifiers or model prompts.
    charts = {
        "score": d["score"], "paints": d["paints"],
        "dims": {key: v["score"] for key, v in d["dims"].items()},
        "checks": {key: dict(row, title=_subject(key, d)) for key, row in d["checks"].items() if row["n"]},
        "months": d["months"], "plates": json.loads((ASSETS / "plates.json").read_text(encoding="utf-8")),
    }
    return json.dumps(charts, ensure_ascii=False, allow_nan=False, separators=(",", ":")).replace("<", "\\u003c")


def render_html(data: dict, *, title: str = "个人 AI 协作报告") -> str:
    title = redact_text(title)
    report = data["report"]
    d = build_report_data(data)
    d["paints"] = _paints(d["materials"])
    reviews = []
    for case in data.get("cases", [])[:3]:
        extra = data.get("reviews", {}).get(case["code"], {})
        reviews.append({**case, **extra})
    nav = _link("elsewhere-b2.svg", "publisher", "elsewhere")
    page = (_head(d, report, title, reviews) + render_activity(d) + _dimensions(d, report, reviews)
            + _moments(d, reviews) + _method(d, report, reviews, data.get("run_totals")))
    script = (ASSETS / "report.js").read_text(encoding="utf-8")
    return f"""<!DOCTYPE html>
<html lang="zh-CN"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="referrer" content="no-referrer">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; img-src data:; font-src data:; style-src 'unsafe-inline'; script-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
<title>else human bench · {escape(title)}</title>
<style>{_styles()}</style></head>
<body><div class="wrap"><main id="book">
{page}
<footer class="folio in">{nav}<a href="#profile">回到开头 ↑</a></footer>{_strip(d)}
</main></div>
<script id="art-data" type="application/json">{_draw_data(d)}</script>
<script>{script}</script></body></html>
"""
