"""Consumer-facing and privacy invariants of a standalone L4 page."""
from html.parser import HTMLParser
import json
import re
import unittest

from semantic.report_html import render_html
from semantic.scoring import aggregate_scores
from tests.test_report_data import fixture


class Inventory(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.external, self.remote_assets, self.ids, self.internal = [], [], set(), []
        self.feed(html)

    def handle_starttag(self, name, pairs):
        attrs = dict(pairs)
        if "id" in attrs:
            self.ids.add(attrs["id"])
        if name == "a":
            if attrs["href"].startswith("#"):
                self.internal.append(attrs["href"][1:])
            else:
                self.external.append(attrs)
        elif attrs.get("src") or name == "link":
            self.remote_assets.append(attrs)


class PageTest(unittest.TestCase):
    def test_only_two_external_links_no_source_bodies_or_remote_dependencies(self):
        page = render_html(fixture())
        inventory = Inventory(page)
        self.assertEqual(len(inventory.external), 2)
        self.assertEqual([a["class"] for a in inventory.external], ["wordmark", "publisher"])
        for a in inventory.external:
            self.assertEqual(a["href"], "https://elsewhere.news/bench")
            self.assertEqual(a["target"], "_blank")
            self.assertIn("noreferrer", a["rel"])
            self.assertIn("noopener", a["rel"])
        self.assertFalse(inventory.remote_assets)
        self.assertFalse(set(inventory.internal) - inventory.ids)
        self.assertNotIn("回到当时", page)
        self.assertNotIn("private-question", page)
        self.assertNotIn("private-session", page)
        self.assertNotIn("private-note", page)
        self.assertNotIn('id="moments"', page)
        self.assertIn("SIL OPEN FONT LICENSE", page.upper())
        self.assertIn("ResizeObserver", page)
        self.assertIn("default-src 'none'", page)
        self.assertNotRegex(page, r"(?:fetch|XMLHttpRequest|sendBeacon)\(")

    def test_analysis_is_text_only_and_context_stays_out_of_the_page(self):
        data = fixture()
        data["cases"] = [dict(code="D1-C1", tier="FAIL", reason="没有明确说明目标。",
                              context="不要在正文中显示的前情", quote="这是虚构的本地提问。")]
        data["reviews"] = {"D1-C1": dict(reason="可以说明要改哪一段。", suggestion="先问我想保留哪些段落。")}
        page = render_html(data, title='标题<script>bad()</script> Authorization: Bearer abcdefghijklmnopqrstuvxyz')
        self.assertNotIn("abcdefghijklmnopqrstuvxyz", page)
        self.assertNotIn("<script>bad()", page)
        self.assertIn("失分分析", page)
        self.assertNotIn("不要在正文中显示的前情", page)
        self.assertEqual(page.count("这是虚构的本地提问。"), 1)
        self.assertIn("先问我想保留哪些段落。", page)
        self.assertIn("可以说明要改哪一段。", page)
        meta = re.search(r'id="art-data" type="application/json">(.*?)</script>', page, re.S)[1]
        self.assertNotIn("虚构的本地提问", meta)
        self.assertNotIn("要改哪一段", meta)
        self.assertEqual(len(json.loads(meta)["plates"]), 6)
        self.assertFalse(set(Inventory(page).internal) - Inventory(page).ids)

    def test_near_threshold_is_never_rounded_to_full_credit_or_display(self):
        for n in (5, 8):
            units = [{"ep_uid": str(i), "inclusion_weight": 1.1 if i == 0 else 1,
                      "checks": [{"check_id": "D2-C1", "verdict": "BASIC"}]} for i in range(n)]
            report = aggregate_scores([], [{"session_key": ["test", "s"], "episodes": units}])
            page = render_html({"report": report})
            self.assertNotIn(f"有效样本量 {n}.0", page)
            self.assertNotIn(f"<td>{n}.0</td>", page)
            self.assertIn(f"有效样本量 不足 {n}", page)
            self.assertEqual("已足额计入综合分" in page, n == 8)
