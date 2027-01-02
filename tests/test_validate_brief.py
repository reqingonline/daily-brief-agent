from __future__ import annotations

import unittest
from datetime import date

from daily_brief_agent import validate_brief as validator


def build_mail(
    *,
    global_count: int = 8,
    history_count: int = 3,
    market: bool = True,
    extra_link: str = "",
    stock_extra_link: str = "",
    hour: str = "05",
    history: bool = True,
    fact_check: bool = True,
) -> str:
    global_items = "".join(
        f'<h3>{i}.【领域】事件 {i}<a href="https://source{i}.example.com/item/{i}">来源</a></h3>'
        for i in range(1, global_count + 1)
    )
    history_items = "".join(f"<h3>{1900 + i}年：历史事件 {i}</h3>" for i in range(history_count))
    futures_html = (
        "<h2>八、国际期货与大宗商品</h2>"
        "<h3>玉米期货 ZC=F</h3><h3>小麦期货 ZW=F</h3><h3>大豆期货 ZS=F</h3>"
        "<h3>黄金期货 GC=F</h3><h3>白银期货 SI=F</h3><h3>铜期货 HG=F</h3>"
    ) if market else ""
    stocks_html = (
        "<h2>九、股票与指数</h2>"
        "<h3>AAPL 苹果｜下一次财报：2026-10-29（预计）</h3>"
        f"<h3>02513.HK 智谱（Z.AI）｜下一次财报：暂无可靠日期</h3>{stock_extra_link}"
    ) if market else ""
    market_html = (
        "<h2>七、市场总览</h2>" + futures_html + stocks_html
        if market
        else ""
    )
    history_html = f'<h2>九、历史上的今天</h2>{history_items}' if history else ""
    fact_check_html = "<h2>三、事实核查</h2>" if fact_check else ""
    return f"""Subject: 每日大事与市场简报 - 2026-08-04 {hour}:00 中国时间
<html><body>
<h2>一、本期 5 个要点</h2>
<h2>二、全球重大事件</h2>{global_items}
{fact_check_html}
<h2>四、国际关系观察</h2>
<h2>五、权威智库报告</h2>
<h2>六、国际战争观察</h2>
{market_html}
{history_html}
<p><a href="https://example.com/source">来源</a>{extra_link}</p>
<h2>数据与方法说明</h2>
</body></html>"""


def build_list_history_mail(history_count: int = 4) -> str:
    mail = build_mail(history_count=0)
    items = "".join(f"<li><strong>{1900 + i}年：历史事件 {i}</strong></li>" for i in range(history_count))
    return mail.replace("<h2>九、历史上的今天</h2>", f"<h2>九、历史上的今天</h2><ol>{items}</ol>")


class ValidateBriefTests(unittest.TestCase):
    def test_valid_weekday_mail_passes(self):
        self.assertEqual(validator.validate(build_mail(), date(2026, 8, 4)), [])

    def test_fact_check_section_is_optional_when_no_candidate_exists(self):
        self.assertEqual(
            validator.validate(build_mail(fact_check=False), date(2026, 8, 4)),
            [],
        )

    def test_weekday_requires_market_sections(self):
        errors = validator.validate(build_mail(market=False), date(2026, 8, 4))
        self.assertIn("weekday_market_sections_missing", errors)

    def test_weekend_allows_market_omission(self):
        self.assertEqual(validator.validate(build_mail(market=False), date(2026, 8, 8)), [])

    def test_weekend_rejects_market_sections(self):
        errors = validator.validate(build_mail(), date(2026, 8, 8))
        self.assertIn("weekend_market_sections_present", errors)

    def test_weekend_skips_earnings_link_validation(self):
        official_news = '<a href="https://www.justice.gov/opa/pr/example">官方公告：美国司法部（2026年8月21日）</a>'
        self.assertEqual(
            validator.validate(build_mail(market=False, extra_link=official_news), date(2026, 8, 8)),
            [],
        )

    def test_late_edition_suppresses_history_section(self):
        for late_hour in ("17", "18"):
            self.assertEqual(
                validator.validate(build_mail(hour=late_hour, history=False), date(2026, 8, 4)),
                [],
            )
            self.assertIn(
                "history_section_forbidden_at_17",
                validator.validate(build_mail(hour=late_hour), date(2026, 8, 4)),
            )

    def test_global_events_have_hard_maximum(self):
        errors = validator.validate(build_mail(global_count=16), date(2026, 8, 4))
        self.assertIn("global_event_count:16_not_in_1_15", errors)

    def test_history_requires_three_to_five_entries(self):
        errors = validator.validate(build_mail(history_count=2), date(2026, 8, 4))
        self.assertIn("history_event_count:2_not_in_3_5", errors)

    def test_history_accepts_semantic_list_items(self):
        self.assertEqual(validator.validate(build_list_history_mail(), date(2026, 8, 4)), [])

    def test_history_accepts_strong_year_paragraph_items(self):
        strong_items = (
            "<h2>九、历史上的今天（1月2日）</h2>"
            "<div><p><strong>1818年：英国土木工程师学会成立</strong>（工程）</p></div>"
            "<div><p><strong>1900年：门户开放照会宣布</strong>（外交）</p></div>"
            "<div><p><strong>1921年：科幻剧《R.U.R.》首演</strong>（文化）</p></div>"
            "<div><p><strong>1959年：苏联发射月球1号</strong>（科学）</p></div>"
        )
        mail = build_mail(history=False).replace("<h2>数据与方法说明</h2>", f"{strong_items}<h2>数据与方法说明</h2>")
        self.assertEqual(validator.validate(mail, date(2026, 8, 4)), [])

        too_few = (
            "<h2>九、历史上的今天（1月2日）</h2>"
            "<div><p><strong>1818年：事件一</strong></p></div>"
            "<div><p><strong>1900年：事件二</strong></p></div>"
        )
        bad_mail = build_mail(history=False).replace("<h2>数据与方法说明</h2>", f"{too_few}<h2>数据与方法说明</h2>")
        self.assertIn("history_event_count:2_not_in_3_5", validator.validate(bad_mail, date(2026, 8, 4)))

    def test_history_must_precede_method_footer(self):
        mail = build_mail().replace("<h2>九、历史上的今天</h2>", "<h2>历史上的今天</h2>").replace(
            "<h2>数据与方法说明</h2>", "<h2>八、数据与方法说明</h2>"
        )
        self.assertEqual(validator.validate(mail, date(2026, 8, 4)), [])

    def test_google_news_links_and_social_sections_are_rejected(self):
        link = '<a href="https://news.google.com/rss/articles/abc">聚合</a>'
        errors = validator.validate(build_mail(extra_link=link), date(2026, 8, 4))
        self.assertIn("google_news_link_present", errors)
        social = build_mail().replace("<h2>三、事实核查</h2>", "<h2>X 平台热帖</h2>")
        self.assertIn("cancelled_social_section_present", validator.validate(social, date(2026, 8, 4)))

    def test_earnings_link_requires_today_and_first_party_domain(self):
        stale = '<a href="https://finance.yahoo.com/quote/AAPL">今日财报：2026-08-03｜官方公告链接</a>'
        errors = validator.validate(build_mail(stock_extra_link=stale), date(2026, 8, 4))
        self.assertIn("earnings_discovery_link_present", errors)
        self.assertIn("earnings_link_date_not_today", errors)

        official = '<a href="https://www.sec.gov/Archives/edgar/data/320193/20260804/results.htm">官方公告</a>'
        self.assertNotIn(
            "earnings_official_domain_unapproved:sec.gov",
            validator.validate(
                build_mail(stock_extra_link=f"今日财报：2026-08-04｜{official}"),
                date(2026, 8, 4),
            ),
        )

    def test_non_earnings_official_links_are_not_treated_as_earnings(self):
        official_news = '<a href="https://www.justice.gov/opa/pr/example">官方公告：美国司法部（2026年8月21日）</a>'
        self.assertEqual(validator.validate(build_mail(extra_link=official_news), date(2026, 8, 4)), [])

    def test_invented_think_tank_author_placeholder_is_rejected(self):
        mail = build_mail().replace("<h2>五、权威智库报告</h2>", "<h2>五、权威智库报告</h2><p>作者：某机构研究团队</p>")
        self.assertIn("think_tank_author_placeholder", validator.validate(mail, date(2026, 8, 4)))

    def test_english_leak_is_rejected(self):
        mail = build_mail().replace("</body>", "<p>The source reportedly awaits approval.</p></body>")
        self.assertIn("english_leak_present", validator.validate(mail, date(2026, 8, 4)))

    def test_source_concentration_is_rejected(self):
        mail = build_mail()
        for i in range(1, 9):
            mail = mail.replace(
                f"https://source{i}.example.com/item/{i}",
                f"https://apnews.com/article/{i}",
            )
        errors = validator.validate(mail, date(2026, 8, 4))
        self.assertIn("source_concentration_exceeded:全球重大事件", errors)

    def test_excessive_bare_homepage_links_are_rejected(self):
        bare_links = (
            '<p><a href="https://www.reuters.com/">路透</a>'
            '<a href="https://www.ft.com/">FT</a>'
            '<a href="https://www.cfr.org/">CFR</a></p>'
        )
        mail = build_mail().replace("<h2>四、国际关系观察</h2>", f"<h2>四、国际关系观察</h2>{bare_links}")
        errors = validator.validate(mail, date(2026, 8, 4))
        self.assertIn("bare_homepage_links_excessive:3", errors)

    def test_earnings_section_does_not_cross_h2_boundaries(self):
        prose_link = (
            '<p>讨论股票与指数走势时引用了'
            '<a href="https://finance.yahoo.com/quote/SPY">官方公告</a></p>'
        )
        mail = build_mail().replace("<h2>四、国际关系观察</h2>", f"<h2>四、国际关系观察</h2>{prose_link}")
        self.assertEqual(validator.validate(mail, date(2026, 8, 4)), [])

    def test_jpm_and_alibaba_official_domains_and_search_query_detection(self):
        jpm_link = '今日财报：2026-08-04｜<a href="https://www.jpmorganchase.com/ir/news/2026/q2">官方公告</a>'
        baba_link = '今日财报：2026-08-04｜<a href="https://www.alibabagroup.com/en-US/document-2026">官方公告</a>'
        self.assertEqual(
            validator.validate(build_mail(stock_extra_link=jpm_link + baba_link), date(2026, 8, 4)),
            [],
        )
        search_link = '今日财报：2026-08-04｜<a href="https://www.apple.com/search?q=earnings">官方公告</a>'
        errors = validator.validate(build_mail(stock_extra_link=search_link), date(2026, 8, 4))
        self.assertIn("earnings_search_page_present", errors)

    def test_war_section_skips_diversity_and_concentration_but_checks_duplicate_titles(self):
        war_items = "".join(
            f'<h3>{i}. 战线变化 {i}<a href="https://understandingwar.org/report/{i}">ISW</a></h3>'
            for i in range(1, 6)
        )
        mail = build_mail().replace("<h2>六、国际战争观察</h2>", f"<h2>六、国际战争观察</h2>{war_items}")
        self.assertEqual(validator.validate(mail, date(2026, 8, 4)), [])

        dup_war = (
            '<h3>同一战线动态</h3><p><a href="https://understandingwar.org/report/1">ISW</a></p>'
            '<h3>同一战线动态</h3><p><a href="https://www.twz.com/news/2">TWZ</a></p>'
        )
        dup_mail = build_mail().replace("<h2>六、国际战争观察</h2>", f"<h2>六、国际战争观察</h2>{dup_war}")
        self.assertIn("duplicate_item_title:国际战争观察", validator.validate(dup_mail, date(2026, 8, 4)))

    def test_history_count_prefers_headings_and_supports_variants(self):
        h3_with_sub_bullets = (
            "<h2>九、历史上的今天</h2>"
            + "".join(
                f"<h3>{1900 + i}年：历史事件 {i}</h3><ul><li>背景</li><li>意义</li></ul>"
                for i in range(4)
            )
        )
        mail_bullets = build_mail(history=False).replace(
            "<h2>数据与方法说明</h2>", f"{h3_with_sub_bullets}<h2>数据与方法说明</h2>"
        )
        self.assertEqual(validator.validate(mail_bullets, date(2026, 8, 4)), [])

        h4_history = (
            "<h2>九、历史上的今天</h2>"
            + "".join(f"<h4>{1900 + i}年：历史事件 {i}</h4><p>说明</p>" for i in range(4))
        )
        mail_h4 = build_mail(history=False).replace(
            "<h2>数据与方法说明</h2>", f"{h4_history}<h2>数据与方法说明</h2>"
        )
        self.assertEqual(validator.validate(mail_h4, date(2026, 8, 4)), [])

        strong_variants = (
            "<h2>九、历史上的今天</h2>"
            "<p><strong>79年1月2日</strong>：早期历史事件，自<strong>1959年</strong>以来影响深远。</p>"
            "<p><strong>1818年1月2日：</strong>机构成立。</p>"
            "<p><strong>1959年</strong>：月球1号发射。</p>"
        )
        mail_strong = build_mail(history=False).replace(
            "<h2>数据与方法说明</h2>", f"{strong_variants}<h2>数据与方法说明</h2>"
        )
        self.assertEqual(validator.validate(mail_strong, date(2026, 8, 4)), [])


if __name__ == "__main__":
    unittest.main()
