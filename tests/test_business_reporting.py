from datetime import date
import sqlite3
import unittest

from business_reporting import ReportFilters, monthly_range, monthly_trend, report_rows, report_school_options, summarize
from business_reporting_views import render_report
from reporting_student import education_stages


class BusinessReportingTests(unittest.TestCase):
    today = date(2026, 6, 15)

    def row(self, metric="grant", when="2026-02-28", student="1", **fields):
        row = {"metric": metric, "date": when, "student_id": student, "source_id": "1",
               "school": "B School", "school_key": "b school", "stage": "secondary",
               "status": "Granted", "href": "/students/1?tab=visa"}
        return {**row, **fields}

    def filters(self, **params):
        return ReportFilters.parse(params, self.today)

    def test_month_filter_includes_last_business_day_and_uses_event_dates(self):
        filters = self.filters(metric="grant", start="2026-02", end="2026-02")
        rows = [self.row(), self.row(when="2026-02-28T13:00:00Z"),
                self.row(metric="signed", when="2025-12-01")]
        self.assertEqual([rows[0]], report_rows(rows, filters)[0])

    def test_verified_total_and_missing_school_are_separately_visible(self):
        missing = self.row(student="2", school="", school_key="", issue="学校待核实")
        unknown = self.row(when="", student="3", issue="缺签发日期")
        invalid = self.row(student="4", countable=False, issue="记录冲突")
        rows = [self.row(), missing, unknown, invalid]
        all_counted, gaps = report_rows(rows, self.filters(metric="grant"))
        self.assertEqual(2, summarize(all_counted, "grant"))
        self.assertEqual(3, len(gaps))
        school_counted, school_gaps = report_rows(rows, self.filters(metric="grant", school="B School"))
        self.assertEqual(1, summarize(school_counted, "grant"))
        self.assertIn(missing, school_gaps)

    def test_counters_deduplicate_people_but_guardian_uses_case(self):
        rows = [self.row(source_id="a"), self.row(source_id="b")]
        self.assertEqual(1, summarize(rows, "grant"))
        self.assertEqual(2, summarize(rows, "guardian"))

    def test_amounts_remain_separate_and_allocation_is_deduplicated(self):
        rows = [self.row(amount_cents=1800, currency="AUD", source_id="1"),
                self.row(amount_cents=500, currency="AUD", source_id="2"),
                self.row(amount_cents=100, currency="USD", source_id="3")]
        self.assertEqual({"AUD": 2300, "USD": 100},
                         summarize([*rows, rows[0]], "commission_received"))

    def test_comparing_years_deduplicates_each_month_and_cumulative(self):
        rows = [self.row(when="2025-01-31", source_id="a"),
                self.row(when="2025-02-14", source_id="b"),
                self.row(when="2026-02-28", source_id="c"),
                self.row(when="2026-03-01", source_id="d")]
        filters = self.filters(metric="trend", year1=2025, year2=2026, cutoff=2)
        trends = monthly_trend(rows, filters)
        self.assertEqual([1, 1], trends[("grant", 2025)]["months"])
        self.assertEqual(1, trends[("grant", 2025)]["total"])
        self.assertEqual([0, 1], trends[("grant", 2026)]["months"])

    def test_school_and_stage_filters_use_normalized_values(self):
        rows = [self.row(school="B School", stages=("higher", "foundation", "bachelor")),
                self.row(student="2", school="B School")]
        self.assertEqual([rows[0]], report_rows(
            rows, self.filters(metric="grant", school=" B   SCHOOL ", stage="bachelor")
        )[0])

    def test_guardian_as_of_and_current_claim_ignore_range_start(self):
        grant = self.row(metric="guardian", when="2020-01-01")
        claim = self.row(metric="commission_available", date=None, amount_cents=123, currency="AUD")
        self.assertEqual([grant], report_rows([grant], self.filters(
            metric="guardian", end="2025-12-01", as_of="1"
        ))[0])
        self.assertEqual([claim], report_rows([claim], self.filters(
            metric="commission_available", start="2025-12-01", end="2025-12-02"
        ))[0])

    def test_guardian_does_not_expose_school_or_stage_without_a_business_link(self):
        for metric in ("guardian", "guardian_fees"):
            filters = self.filters(metric=metric, school="B School", stage="primary")
            self.assertNotIn("school", filters.parameters())
            self.assertNotIn("stage", filters.parameters())
            html = render_report(filters, [], {}, (metric,), [], "csrf")
            self.assertNotIn('name="school"', html)
            self.assertNotIn('name="stage"', html)

    def test_unverified_amount_appears_only_in_pending_details(self):
        unresolved = self.row(metric="guardian_fees", amount_cents=None, issue="收费关联待核实")
        counted, pending = report_rows([unresolved], self.filters(metric="guardian_fees"))
        self.assertEqual([], counted)
        self.assertEqual([unresolved], pending)

    def test_known_school_stream_matches_combined_and_marks_exact_stage_pending(self):
        row = self.row(stage="", stages=("school",))
        self.assertEqual([row], report_rows([row], self.filters(metric="grant", stage="school"))[0])
        self.assertEqual(([], [row]), report_rows([row], self.filters(metric="grant", stage="primary")))
        self.assertEqual(([], []), report_rows([row], self.filters(metric="grant", stage="higher")))

    def test_trend_finance_months_preserve_currency_and_allocations(self):
        rows = [
            self.row(metric="commission_received", when="2026-05-16", amount_cents=120000, currency="AUD", source_id="may"),
            self.row(metric="commission_received", when="2026-06-10", amount_cents=80000, currency="AUD", source_id="june"),
            self.row(metric="commission_received", when="2026-06-11", amount_cents=500, currency="CNY", source_id="cny"),
        ]
        filters = self.filters(metric="trend", chart_metric="commission_received",
                               trend_mode="monthly", year1=2025, year2=2026, cutoff=6)
        trends = monthly_trend([*rows, rows[0]], filters, ("commission_received",))
        only, = trends.values()
        self.assertEqual({"AUD": 200000, "CNY": 500}, only["total"])
        self.assertEqual([{"AUD": 120000}, {"AUD": 80000, "CNY": 500}], only["months"][-2:])
        html = render_report(filters, rows, {}, ("trend", "commission_received"), [], "csrf")
        self.assertIn("AUD 1,200.00", html)
        self.assertIn("CNY 5.00", html)
        self.assertIn("currency=AUD", html)
        aud, _ = report_rows(rows, self.filters(metric="commission_received", currency="AUD"))
        self.assertEqual({"AUD": 200000}, summarize(aud, "commission_received"))

    def test_range_chart_preserves_partial_month_boundaries_and_currency(self):
        rows = [
            self.row(metric="commission_received", when="2026-05-01", amount_cents=700, currency="AUD", source_id="early"),
            self.row(metric="commission_received", when="2026-05-16", amount_cents=120000, currency="AUD", source_id="may"),
            self.row(metric="commission_received", when="2026-06-10", amount_cents=80000, currency="AUD", source_id="june"),
            self.row(metric="commission_received", when="2026-06-11", amount_cents=500, currency="CNY", source_id="cny"),
        ]
        filters = self.filters(metric="trend", chart_metric="commission_received", trend_mode="range",
                               start="2026-05-15", end="2026-06-10", currency="AUD")
        html = render_report(filters, rows, {}, ("trend", "commission_received"), [], "csrf")
        self.assertIn("AUD 2,000.00", html)
        self.assertIn("start=2026-05-15&amp;end=2026-05-31", html)
        self.assertIn("start=2026-06-01&amp;end=2026-06-10", html)
        self.assertNotIn("CNY 5.00", html)
        self.assertNotIn("AUD 1,207.00", html)

    def test_school_report_group_uses_stage_for_primary_middle_and_high_school(self):
        primary = self.row(student="p", stages=education_stages("小学"), date_of_birth="2008-02-28")
        middle = self.row(student="m", stages=education_stages("初中"), date_of_birth="2007-01-21")
        high = self.row(student="h", stages=education_stages("高中"), date_of_birth="2005-01-21")
        university = self.row(student="u", stages=education_stages("本科"), date_of_birth="2010-01-21")
        counted, pending = report_rows([primary, middle, high, university],
                                       self.filters(metric="grant", stage="school"))
        self.assertEqual([primary, middle, high], counted)
        self.assertEqual([], pending)

    def test_guardian_cumulative_chart_keeps_all_history_and_exact_end(self):
        rows = [self.row(metric="guardian", when=day, source_id=day)
                for day in ("2010-12-02", "2026-03-01", "2026-03-02")]
        filters = self.filters(metric="trend", chart_metric="guardian", trend_mode="range",
                               end="2026-03-01", as_of="1")
        months, total, pending = monthly_range(rows, filters, "guardian")
        self.assertEqual(2, total)
        self.assertEqual(0, pending)
        self.assertEqual((date(2010, 12, 1), date(2010, 12, 31), 1), months[0])
        self.assertEqual((date(2026, 3, 1), date(2026, 3, 1), 1), months[-1])

    def test_year_over_year_styles_render_the_same_month_drilldowns(self):
        rows = [
            self.row(when="2025-02-12", source_id="1"),
            self.row(when="2026-02-11", source_id="2"),
            self.row(when="2026-02-12", source_id="3", student="2"),
            self.row(metric="signed", when="2026-02-12", source_id="4"),
        ]
        for style, mark_class in (("", "br-yoy-bar"), ("line", "br-yoy-point")):
            with self.subTest(style=style):
                filters = self.filters(metric="trend", year1=2025, year2=2026, cutoff=2,
                                       stage="school", chart_style=style)
                self.assertEqual(style or "bar", filters.parameters()["chart_style"])
                html = render_report(filters, rows, {}, ("trend", "signed", "grant"), [], "csrf")
                self.assertEqual(8, html.count(f'class="{mark_class} '))
                self.assertIn("<h2>签约人数</h2>", html)
                self.assertIn("<h2>学生签证下签</h2>", html)
                self.assertIn("同期差额 +1 人", html)
                self.assertIn("2026年2月 2人", html)
                self.assertIn("metric=grant&amp;stage=school", html)
                self.assertIn("start=2026-02-01&amp;end=2026-02-28", html)
                self.assertIn("chart_style=" + ("bar" if style else "line"), html)

    def test_guardian_trend_counts_cases_for_same_student(self):
        rows = [self.row(metric="guardian", source_id=case_id) for case_id in ("11", "12")]
        filters = self.filters(metric="trend", chart_metric="guardian", year1=2025, year2=2026, cutoff=2)
        series = monthly_trend(rows, filters, ("guardian",))
        self.assertEqual([0, 2], series[("guardian", 2026)]["months"])
        self.assertEqual(2, series[("guardian", 2026)]["total"])

    def test_overview_applies_relevant_filters_and_respects_permissions(self):
        rows = [self.row(metric="signed"), self.row(metric="guardian", student="2"),
                self.row(metric="commission_received", amount_cents=99000, currency="AUD")]
        filters = self.filters(metric="overview", school="B School", start="2026-02-01", end="2026-02-28")
        html = render_report(filters, rows, {}, ("overview", "signed", "guardian"), [], "csrf", today=self.today)
        self.assertIn("综合总览", html)
        self.assertIn("全体学生", html)
        self.assertIn("全部案件", html)
        self.assertIn("1 宗", html)
        self.assertNotIn("佣金实收", html)
        self.assertNotIn("AUD 990.00", html)

    def test_current_claim_chart_keeps_known_school_and_currencies_separate(self):
        rows = [
            self.row(metric="commission_available", school="B School", currency="AUD", amount_cents=2300, source_id="b1"),
            self.row(metric="commission_available", school="B School", currency="CNY", amount_cents=1200, source_id="b2"),
            self.row(metric="commission_available", school="", school_key="", currency="AUD", amount_cents=500, source_id="x"),
        ]
        html = render_report(self.filters(metric="commission_available"), rows, {},
                             ("commission_available",), [], "csrf", today=self.today)
        self.assertIn("按学校看当前可 CLAIM", html)
        self.assertIn("AUD 23.00", html)
        self.assertIn("CNY 12.00", html)
        self.assertIn("学校待核实", html)
        self.assertIn("school=b+school", html)

    def test_range_chart_nav_preserves_period_school_and_currency(self):
        filters = self.filters(metric="trend", chart_metric="commission_received", trend_mode="range",
                               start="2025-01-01", end="2026-01-31", school="B School", currency="AUD")
        html = render_report(filters, [], {}, ("trend", "commission_received"), [], "csrf")
        self.assertIn("metric=commission_received&amp;end=2026-01-31&amp;start=2025-01-01"
                      "&amp;school=b+school&amp;currency=AUD", html)

    def test_school_options_only_use_permitted_sources_and_live_catalog_entries(self):
        with sqlite3.connect(":memory:") as db:
            db.executescript("""
                CREATE TABLE schools(school_name TEXT, deleted_at TEXT);
                CREATE TABLE higher_education_providers(provider_name TEXT, active_status TEXT, review_status TEXT);
                CREATE TABLE students(student_id TEXT, deleted_at TEXT);
                CREATE TABLE coe_oshc(student_id TEXT, school_name TEXT, coe_provider TEXT, document_kind TEXT);
                INSERT INTO schools VALUES ('Directory School',NULL), ('Deleted School','2026-01-01');
                INSERT INTO higher_education_providers VALUES
                    ('Active University','Active','Approved'), ('Rejected University','Active','Rejected');
                INSERT INTO students VALUES ('1',NULL), ('2','2026-01-01');
                INSERT INTO coe_oshc VALUES
                    ('1','','CoE School','COE'), ('1','Insurer','','OSHC'), ('2','Deleted Student School','','COE');
            """)
            options = report_school_options(db, school_library=True, higher_education=True, coe=True)
            limited = report_school_options(db, school_library=True, higher_education=False, coe=False)
        self.assertEqual({
            "directory school": "Directory School",
            "active university": "Active University",
            "coe school": "CoE School",
        }, options)
        self.assertEqual({"directory school": "Directory School"}, limited)

    def test_report_offers_known_school_without_result_rows(self):
        filters = self.filters(metric="grant", school="Zero Result School", view="records")
        html = render_report(filters, [], {}, ("grant",), [], "csrf",
                             school_options={"zero result school": "Zero Result School"})
        self.assertIn('<option value="zero result school" selected>Zero Result School</option>', html)
        self.assertIn("0 人", html)
        self.assertIn("此查询没有记录", html)

    def test_details_distinguish_student_counts_record_counts_and_pending_inclusion(self):
        rows = [
            self.row(metric="coe", source_id="one", issue="课程待核实"),
            self.row(metric="coe", source_id="two"),
            self.row(metric="coe", source_id="three", student="2", when="", issue="签发日期待核实"),
        ]
        records = render_report(self.filters(metric="coe", view="records"), rows, {},
                                ("coe",), [], "csrf")
        self.assertIn("1 名学生 · 2 条业务记录", records)
        pending = render_report(self.filters(metric="coe", view="pending"), rows, {},
                                ("coe",), [], "csrf")
        self.assertIn("2 名学生 · 2 条待核实记录", pending)
        self.assertIn("已计入 1 条 · 未计入 1 条", pending)
        self.assertIn("已计入本次统计", pending)
        self.assertIn("未计入本次统计", pending)

    def test_bad_date_order_rejected(self):
        with self.assertRaises(ValueError):
            self.filters(start="2026-06-30", end="2026-01")

    def test_detail_view_escapes_record_data_and_rejects_non_crm_links(self):
        filters = self.filters(metric="grant", view="records")
        row = self.row(href="javascript:alert(1)", status="<script>unsafe</script>")
        html = render_report(filters, [row], {"1": {"name": "<Student>"}}, ("grant",), [], "csrf")
        self.assertIn("&lt;Student&gt;", html)
        self.assertIn("&lt;script&gt;unsafe&lt;/script&gt;", html)
        self.assertNotIn("javascript:", html)
        self.assertNotIn("佣金实收", html)


if __name__ == "__main__":
    unittest.main()
