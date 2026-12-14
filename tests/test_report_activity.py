"""Check the activity view against synthetic, public-safe aggregates."""
import unittest

from metrics.m_layer import compute
from semantic.report_activity import render_activity
from semantic.report_data import build_report_data
from tests.test_metrics import session, turn
from tests.test_report_data import fixture


class ActivityTests(unittest.TestCase):
    def test_chart_buttons_and_all_months_have_a_table_fallback(self):
        d = build_report_data(fixture())
        d["paints"] = [
            dict(key=key, zh=name, weight=1 / 3, hex="#555555")
            for key, name in (("frontend_ui", "界面"), ("data_tables", "数据"), ("docs_content", "文档"))
        ]
        page = render_activity(d)
        self.assertEqual(page.count("data-month="), 2)
        for token in ('<section id="activity">', '<img data-base="month" alt=', '<img data-base="mat" alt=',
                      'data-mode="actions"', 'data-mode="month"', 'id="mlegend"', 'id="month-summary"',
                      '2026-01 – 2026-02', 'agent 1</td>', 'agent 2</td>', '图中各类合计 3 次', '33.3%'):
            self.assertIn(token, page)
        self.assertNotIn(" src=", page)
        self.assertNotIn("private-", page)
        d["monthlyMaterials"] = False
        page = render_activity(d)
        self.assertNotIn("data-mode", page)
        self.assertEqual(page.count("data-month="), 2)

    def test_historical_amounts_and_month_range_without_card(self):
        data = {"report": {}, "rawM1": {
            "active_span": ["2026-08-10", "2026-09-12"], "active_days": 3, "total_human_turns": 9,
            "session_counts": {"all_human_sessions_count": 4},
            "token_usage": {"total": {"total_tokens": 230, "unpriced_tokens": 30, "priced_tokens": 200}},
            "priced_subtotal_usd": 0.12, "account_id": "private-account",
        }}
        page = render_activity(build_report_data(data))
        for token in ("2026-08 – 2026-09", "230 个 Token", "30 个 Token 未能定价", "0.12 美元",
                      "4 场对话", "9 条消息"):
            self.assertIn(token, page)
        for token in ("private-account", "None", "data-month", "data-mode", "本次评测消耗"):
            self.assertNotIn(token, page)
        data["rawM1"]["active_span"][0] = "2026-08-10</p><script>"
        self.assertNotIn("<script>", render_activity(build_report_data(data)))

    def test_unknown_materials_are_distinct_from_observed_zero(self):
        d = build_report_data({"report": {}, "card": {"使用规模": {"已记录的总 Token": 0}}})
        d["paints"] = [{"key": "pure_chat", "zh": "纯对话", "hex": "#555555", "weight": 1}]
        html = render_activity(d)
        self.assertIn('<div class="kpi-val">0</div>', html)
        self.assertIn("无法确认改过哪些材料", html)
        self.assertNotIn("纯对话", html)
        self.assertNotIn("100%", html)
        d["materials"] = dict.fromkeys(d["materials"], 0)
        html = render_activity(d)
        self.assertIn("没有观察到这六类材料的改动", html)
        self.assertNotIn("无法确认改过哪些材料", html)

    def test_missing_receipts_do_not_turn_into_observed_zeroes(self):
        row = session("mock", turn(0), substantive=False)
        row["turns"][0]["tool_history_status"] = "missing"
        _, card = compute([row])
        d = build_report_data({"report": {}, "card": card, "sessions": [row]})
        self.assertIsNone(d["tokens"])
        page = render_activity(d)
        self.assertIn("没有可用的 Token 用量记录", page)
        self.assertIn("没有观察到维护可复用材料的记录", page)
        for text in ("能定价的 Token", "未能定价的 Token", "维护过 0 份", "0 个 Token", "0.00 美元"):
            self.assertNotIn(text, page)
        d.update(tokens=0, pricedTokens=0, unpricedTokens=0, maintained=2, reused=0)
        page = render_activity(d)
        self.assertEqual(page.count('<div class="kpi-val">0</div>'), 3)
        self.assertIn("维护过 2 份", page)
        self.assertIn("未观察到其他会话再次读取", page)

    def test_cross_month_turns_are_counted_in_the_session_start_month(self):
        data = fixture()
        # Two sessions open in February. January has one longer session that spans both months.
        data["sessions"][0]["turns"].append(turn(32 * 86400))
        page = render_activity(build_report_data(data))
        self.assertIn("2 月开始的对话最多，共 2 场", page)
        self.assertIn("在 1 月开始的 1 场对话里，你发的消息最多，共 3 条", page)
        self.assertIn("计入会话开始的月份", page)
        self.assertIn("活跃天数按实际发言日期统计", page)

    def test_multi_year_axis_and_escaping(self):
        d = build_report_data(fixture())
        d["months"][0]["month"] = "2025-02"
        d["byagent"][0]["name"] = "<test>"
        d["paints"] = [dict(key="docs_content", zh="<sample>", hex="#f00;url(invalid)", weight=1)]
        page = render_activity(d)
        self.assertIn("overflow-x:auto", page)
        self.assertIn("<span>2025-02</span><span>2026-02</span>", page)
        self.assertIn("&lt;sample&gt;", page)
        self.assertIn("&lt;test&gt;", page)
        self.assertNotIn("url(invalid)", page)
