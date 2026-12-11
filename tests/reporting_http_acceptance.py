"""HTTP acceptance for the task-owned, schema-only reporting staging fixture."""

from html.parser import HTMLParser
from http.client import HTTPConnection
import json
from pathlib import Path
import re
import sqlite3
from urllib.parse import parse_qs, urlencode, urlsplit
import unittest


ROOT = Path(__file__).resolve().parents[1] / "STAGING_DATA"
DATABASE = ROOT / "database/staging.db"


class ReportLinks(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.hrefs = []
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if tag == "a" and "href" in values:
            self.hrefs.append(values["href"])


class ReportingHTTPTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        config = json.loads((ROOT / "staging.json").read_text())
        receipt = json.loads((ROOT / "schema-fixture-receipt.json").read_text())
        assert config["root"] == str(ROOT)
        assert receipt["target"] == str(DATABASE) and receipt["business_rows_copied"] == 0
        cls.port = config["admin_port"]
        cls.namespace = config["namespace"]
        status, _, health = cls.request("/health")
        data = json.loads(health)
        assert status == 200 and data["database_path"] == str(DATABASE)
        assert data["storage_path"] == str(ROOT / "storage") and data["environment"] == "staging"

    @classmethod
    def request(cls, path, *, form=None, cookie=""):
        value = urlencode(form).encode() if form is not None else None
        headers = {"User-Agent": "CRM reporting acceptance desktop"}
        if cookie:
            headers["Cookie"] = cookie
        if form is not None:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        request = HTTPConnection("127.0.0.1", cls.port, timeout=20)
        try:
            request.request("POST" if form is not None else "GET", path, value, headers)
            response = request.getresponse()
            return response.status, dict(response.getheaders()), response.read().decode()
        finally:
            request.close()

    @classmethod
    def login(cls, username):
        status, headers, _ = cls.request("/login", form={
            "username": username,
            "password": "SyntheticReportFixture26!",
        })
        assert status in {302, 303}, status
        cookie = headers["Set-Cookie"].split(";", 1)[0]
        assert cookie.startswith(cls.namespace + "aaie_session=")
        return cookie

    def report(self, path, cookie):
        status, headers, html = self.request(path, cookie=cookie)
        self.assertEqual(200, status, html[:400])
        self.assertIn("no-store", headers.get("Cache-Control", ""))
        return html

    def test_signed_grant_and_trend_drilldowns(self):
        cookie = self.login("reporting-admin")
        signed = self.report("/reports?metric=signed&start=2025-12-01&end=2025-12-31", cookie)
        self.assertIn('data-nav-key="reports"', signed)
        details = next(link for link in ReportLinks(signed).hrefs if "view=records" in link)
        html = self.report(details, cookie)
        self.assertIn("Reporting Lin", html)
        self.assertIn("2025-12-12", html)
        self.assertNotIn("2026-02-14", html)
        trend = self.report("/reports?metric=trend&year1=2025&year2=2026&cutoff=2", cookie)
        links = ReportLinks(trend).hrefs
        detail = next(link for link in links
                      if all(text in link for text in ("metric=grant", "view=records", "start=2026-02-01")))
        feb = self.report(detail, cookie)
        self.assertIn("Reporting Lin", feb)
        self.assertIn("2026-02-14", feb)
        self.assertIn('class="br-yoy-bar br-series-1"', trend)
        self.assertIn('class="br-yoy-bar br-series-2"', trend)
        line_url = next(link for link in links if "chart_style=line" in link)
        line = self.report(line_url, cookie)
        self.assertIn('class="br-yoy-point br-series-1"', line)
        self.assertIn('class="br-yoy-point br-series-2"', line)
        self.assertIn("<h2>签约人数</h2>", line)
        self.assertIn("<h2>学生签证下签</h2>", line)
        self.assertIn(detail, ReportLinks(line).hrefs)
        school = self.report("/reports?metric=grant&start=2026-02&end=2026-02&school=b+school"
                             "&stage=school&view=records", cookie)
        self.assertIn("Reporting Lin", school)
        self.assertIn("B School", school)
        other = self.report("/reports?metric=grant&start=2026-02&end=2026-02&school=a+school"
                             "&view=records", cookie)
        self.assertNotIn("Reporting Lin", other)

    def test_pending_and_finance_permission_by_direct_link(self):
        admin = self.login("reporting-admin")
        viewer = self.login("reporting-viewer")
        html = self.report("/reports?metric=coe&view=pending", viewer)
        self.assertIn("Reporting Lin", html)
        self.assertNotIn("佣金实收", html)
        self.assertEqual(403, self.request(
            "/reports?metric=commission_received&view=records", cookie=viewer
        )[0])
        self.assertEqual(200, self.request("/reports?metric=commission_received", cookie=admin)[0])
        status, headers, _ = self.request("/reports")
        self.assertEqual((303, "/login"), (status, headers["Location"]))

    def test_ordinary_coe_manual_and_reviewed_dates_reach_the_school_report(self):
        import uuid

        student = "99062001"
        cookie = self.login("reporting-admin")
        target = f"/students/{student}/coe"
        page = self.report("/reports", cookie)
        csrf = re.search(r'name="csrf" value="([^"]+)"', page)[1]
        with sqlite3.connect(DATABASE.as_uri() + "?mode=ro", uri=True) as db:
            cycle = db.execute(
                "SELECT id FROM application_cycles WHERE student_id=? AND cycle_type='initial'", (student,)
            ).fetchone()[0]
        suffix = uuid.uuid4().hex[:8]
        manual_school = "Manual CoE " + suffix
        review_school = "Reviewed CoE " + suffix
        status, headers, _ = self.request(target, cookie=cookie, form={
            "csrf": csrf, "document_kind": "COE", "coe_provider": manual_school,
            "coe_application_cycle_id": cycle, "coe_issued_date": "08/07/2026",
            "coe_start_date": "01/02/2027",
        })
        self.assertEqual(303, status)
        self.assertIn("tab=coe", headers["Location"])

        boundary = "reporting-coe-" + suffix
        fields = {"csrf":csrf, "coe_application_cycle_id":cycle}
        chunks = []
        for name, value in fields.items():
            chunks.extend((f"--{boundary}", f'Content-Disposition: form-data; name="{name}"', "", str(value)))
        chunks.extend((
            f"--{boundary}",
            f'Content-Disposition: form-data; name="file"; filename="fixture-coe-{suffix}.txt"',
            "Content-Type: text/plain", "", "Confirmation of Enrolment", f"Provider: {review_school}",
            f"--{boundary}--", "",
        ))
        data = (chr(13) + chr(10)).join(chunks).encode()
        request = HTTPConnection("127.0.0.1", self.port, timeout=20)
        try:
            request.request("POST", target, data, {
                "Cookie": cookie, "Content-Type": "multipart/form-data; boundary=" + boundary,
            })
            response = request.getresponse()
            self.assertEqual(303, response.status)
            review = response.getheader("Location")
            response.read()
        finally:
            request.close()
        self.assertIn("/upload-review/", review)
        review_status, _, review_body = self.request(review, cookie=cookie)
        self.assertEqual(200, review_status)
        self.assertIn('name="extract_coe_issued_date_0"', review_body)
        review_form = {
            "csrf": csrf, "confirm_item_0": "1", "document_type_0": "COE",
            "extract_coe_provider_0": review_school, "intake_defer_0": "1",
            "coe_application_cycle_id": cycle, "extract_coe_issued_date_0": "31/02/2026",
        }
        invalid_status, invalid_headers, invalid_body = self.request(
            review + "/confirm", form=review_form, cookie=cookie
        )
        self.assertEqual(303, invalid_status, invalid_body[:200])
        self.assertIn(review, invalid_headers["Location"])
        with sqlite3.connect(DATABASE.as_uri() + "?mode=ro", uri=True) as db:
            self.assertEqual(0, db.execute(
                "SELECT count(*) FROM coe_oshc WHERE school_name=?", (review_school,)
            ).fetchone()[0])
        review_form["extract_coe_issued_date_0"] = "09/07/2026"
        saved_status, saved_headers, _ = self.request(review + "/confirm", form=review_form, cookie=cookie)
        self.assertEqual(303, saved_status)
        self.assertIn("tab=coe", saved_headers["Location"])
        replay_status, _, _ = self.request(review + "/confirm", form=review_form, cookie=cookie)
        self.assertEqual(303, replay_status)

        with sqlite3.connect(DATABASE.as_uri() + "?mode=ro", uri=True) as db:
            db.execute("PRAGMA query_only=ON")
            self.assertEqual([(manual_school, "2026-07-08"), (review_school, "2026-07-09")], db.execute(
                "SELECT school_name,coe_issued_date FROM coe_oshc WHERE school_name IN (?,?) ORDER BY school_name",
                (manual_school, review_school),
            ).fetchall())
            self.assertEqual((None,), db.execute(
                "SELECT coe_issued_date FROM coe_oshc WHERE school_name='B School' AND student_id=?", (student,)
            ).fetchone())
        tab_status, _, tab_html = self.request(f"/students/{student}/tab/coe", cookie=cookie)
        self.assertEqual(200, tab_status)
        self.assertIn("CoE 签发日期", tab_html)
        self.assertIn("08/07/2026", tab_html)
        self.assertIn("09/07/2026", tab_html)
        for school, issued in ((manual_school, "2026-07-08"), (review_school, "2026-07-09")):
            params = urlencode({"metric":"coe", "school":school, "start":"2026-07", "end":"2026-07", "view":"records"})
            html = self.report("/reports?" + params, cookie)
            self.assertIn("1 人", html)
            self.assertIn("Reporting Lin", html)
            self.assertIn(issued, html)

        grants = self.report("/reports?metric=grant", cookie)
        self.assertIn(f'<option value="{manual_school.lower()}">{manual_school}</option>', grants)
        zero_grants = urlencode({"metric": "grant", "school": manual_school, "start": "2026-07",
                                "end": "2026-07", "view": "records"})
        empty = self.report("/reports?" + zero_grants, cookie)
        self.assertIn("0 人", empty)
        self.assertIn("0 名学生 · 0 条业务记录", empty)
        self.assertIn("此查询没有记录", empty)

    def test_guardian_grant_and_fees_use_the_march_grant(self):
        cookie = self.login("reporting-admin")
        grants = self.report("/reports?metric=guardian&start=2026-03&end=2026-03&view=records", cookie)
        self.assertIn("Reporting Parent", grants)
        self.assertIn("2026-03-07", grants)
        self.assertNotIn('name="school"', grants)
        fees = self.report("/reports?metric=guardian_fees&start=2026-03&end=2026-03&view=records", cookie)
        self.assertIn("AUD 900.00", fees)
        self.assertIn("Reporting fixture guardian service fee", fees)
        earlier = self.report("/reports?metric=guardian_fees&start=2026-02&end=2026-02&view=records", cookie)
        self.assertNotIn("AUD 900.00", earlier)

    def test_guardian_cumulative_chart_matches_cutoff_for_cases_and_fees(self):
        cookie = self.login("reporting-admin")
        for metric, expected in (("guardian", "Reporting Parent"), ("guardian_fees", "AUD 900.00")):
            for end, included in (("2026-03-01", False), ("2026-03-07", True)):
                with self.subTest(metric=metric, end=end):
                    path = "/reports?" + urlencode(dict(metric=metric, as_of=1, end=end, view="records"))
                    summary = self.report(path, cookie)
                    self.assertEqual(included, expected in summary)
                    chart_url = next(link for link in ReportLinks(summary).hrefs if "chart_metric=" in link)
                    query = parse_qs(urlsplit(chart_url).query)
                    self.assertEqual([end], query.get("end"))
                    self.assertEqual(["1"], query.get("as_of"))
                    chart = self.report(chart_url, cookie)
                    self.assertIn(f"截至 {end} 累计", chart)
                    detail_links = [link for link in ReportLinks(chart).hrefs if "view=records" in link]
                    for is_cumulative in (False, True):
                        detail_url = next(link for link in detail_links
                                          if ("as_of=1" in link) == is_cumulative and f"end={end}" in link)
                        self.assertEqual(included, expected in self.report(detail_url, cookie))

    def test_university_offer_retains_april_acceptance_and_has_exact_source(self):
        cookie = self.login("reporting-admin")
        html = self.report("/reports?metric=university&start=2026-04&end=2026-04&view=records", cookie)
        self.assertIn("Reporting Chen", html)
        self.assertIn("2026-04-10", html)
        self.assertIn("已撤回", html)
        source = next(link for link in ReportLinks(html).hrefs if "report_offer_id" in link)
        exact = self.report(source.split("#", 1)[0], cookie)
        self.assertIn("Fixture University", exact)
        self.assertIn("Reporting Chen", exact)
        self.assertIn("2026-04-10", exact)
        viewer = self.login("reporting-viewer")
        self.assertEqual(403, self.request(source.split("#", 1)[0], cookie=viewer)[0])

    def test_commission_claim_and_partial_cash_use_separate_months(self):
        cookie = self.login("reporting-admin")
        for metric, month, amount in (
            ("commission_claimed", "2026-04", "AUD 2,000.00"),
            ("commission_received", "2026-05", "AUD 1,200.00"),
            ("commission_received", "2026-06", "AUD 800.00"),
        ):
            params = urlencode({"metric": metric, "start": month, "end": month,
                                "view": "records", "school": "fixture university"})
            html = self.report("/reports?" + params, cookie)
            self.assertIn(amount, html)
            self.assertIn("Reporting Chen", html)
        available = self.report("/reports?metric=commission_available&view=records", cookie)
        self.assertIn("AUD 1,300.00", available)
        self.assertNotIn("AUD 2,000.00", available)

    def test_overview_and_currency_chart_drill_down_to_exact_receipt_rows(self):
        cookie = self.login("reporting-admin")
        overview = self.report("/reports?start=2026-05-01&end=2026-06-30&school=fixture+university", cookie)
        self.assertIn("综合总览", overview)
        self.assertIn("AUD 2,000.00", overview)
        self.assertIn("AUD 1,300.00", overview)
        total = next(link for link in ReportLinks(overview).hrefs
                     if all(value in link for value in ("metric=commission_received", "start=2026-05-01", "view=records")))
        detail = self.report(total, cookie)
        self.assertIn("AUD 1,200.00", detail)
        self.assertIn("AUD 800.00", detail)
        scoped_chart = next(link for link in ReportLinks(detail).hrefs if "trend_mode=range" in link)
        scoped = self.report(scoped_chart, cookie)
        self.assertIn("2026-05-01 至 2026-06-30 合计", scoped)
        self.assertIn("AUD 2,000.00", scoped)
        self.assertIn("AUD 1,200.00", scoped)
        self.assertIn("AUD 800.00", scoped)
        trend = self.report("/reports?metric=trend&chart_metric=commission_received&year1=2025&year2=2026"
                            "&cutoff=6&school=fixture+university", cookie)
        line_url = next(link for link in ReportLinks(trend).hrefs if "chart_style=line" in link)
        line_query = parse_qs(urlsplit(line_url).query)
        self.assertEqual(["fixture university"], line_query["school"])
        self.assertEqual(["6"], line_query["cutoff"])
        line = self.report(line_url, cookie)
        self.assertIn('class="br-yoy-point br-series-2"', line)
        self.assertIn("同期差额 +AUD 2,000.00", line)
        for month, amount, other in (("05", "AUD 1,200.00", "AUD 800.00"), ("06", "AUD 800.00", "AUD 1,200.00")):
            target = next(link for link in ReportLinks(trend).hrefs
                          if all(value in link for value in (
                              "metric=commission_received", "currency=AUD", f"start=2026-{month}-01", "view=records",
                          )))
            self.assertIn(target, ReportLinks(line).hrefs)
            records = self.report(target, cookie)
            self.assertIn(amount, records)
            self.assertNotIn(other, records)

    def test_all_approved_charts_render_and_finance_cannot_be_reached_by_viewers(self):
        admin = self.login("reporting-admin")
        for metric, label in (
            ("coe", "CoE 学生"), ("refusal", "学生签证拒签"), ("university", "大学录取"),
            ("guardian", "590 下签"), ("guardian_fees", "590 对应服务费"),
            ("commission_received", "佣金实收"), ("commission_claimed", "佣金已申领"),
        ):
            with self.subTest(metric=metric):
                chart = self.report(f"/reports?metric=trend&chart_metric={metric}&year1=2025&year2=2026"
                                    "&cutoff=12&trend_mode=monthly", admin)
                self.assertIn('class="panel br-chart"', chart)
                self.assertIn(label, chart)
                self.assertIn("2026 年累计", chart)
                self.assertNotIn("2025 年累计", chart)
        school_chart = self.report("/reports?metric=commission_available", admin)
        self.assertIn("按学校看当前可 CLAIM", school_chart)
        self.assertIn("Fixture University", school_chart)
        school_detail = next(link for link in ReportLinks(school_chart).hrefs if
                             all(value in link for value in ("school=fixture+university", "currency=AUD", "view=records")))
        self.assertIn("AUD 1,300.00", self.report(school_detail, admin))
        viewer = self.login("reporting-viewer")
        overview = self.report("/reports?metric=overview", viewer)
        for forbidden in ("佣金实收", "佣金已申领", "当前可 CLAIM", "590 对应服务费"):
            self.assertNotIn(forbidden, overview)
        self.assertEqual(403, self.request("/reports?metric=trend&chart_metric=commission_received", cookie=viewer)[0])

    def test_range_return_keeps_dates_school_and_currency(self):
        admin = self.login("reporting-admin")
        fees = self.report("/reports?metric=commission_received&start=2026-05-10&end=2026-06-11"
                           "&school=fixture+university&currency=AUD", admin)
        graph_url = next(link for link in ReportLinks(fees).hrefs if "trend_mode=range" in link)
        graph = self.report(graph_url, admin)
        current = next(link for link in ReportLinks(graph).hrefs
                       if "metric=commission_received" in link and "view=" not in link)
        query = parse_qs(urlsplit(current).query)
        self.assertEqual({
            "metric": ["commission_received"], "start": ["2026-05-10"], "end": ["2026-06-11"],
            "school": ["fixture university"], "currency": ["AUD"],
        }, query)
        self.assertIn("AUD 2,000.00", self.report(current, admin))

    def test_pending_counts_explain_whether_record_contributed_to_summary(self):
        admin = self.login("reporting-admin")
        signed = self.report("/reports?metric=signed&start=2025-12&end=2025-12&view=pending", admin)
        self.assertIn("1 名学生 · 1 条待核实记录 · 已计入 1 条 · 未计入 0 条", signed)
        self.assertIn("已计入本次统计", signed)
        coe = self.report("/reports?metric=coe&school=b+school&view=pending", admin)
        self.assertIn("未计入本次统计", coe)

    def test_report_reads_leave_business_records_unchanged(self):
        tables = ("students", "visa_cases", "visa_decision_events", "higher_education_offers",
                  "revenue_fee_items", "revenue_claims", "revenue_payments", "revenue_payment_allocations")
        def snapshot():
            with sqlite3.connect(DATABASE.as_uri() + "?mode=ro", uri=True) as db:
                db.execute("PRAGMA query_only=ON")
                return {table: db.execute("SELECT * FROM " + table + " ORDER BY rowid").fetchall()
                        for table in tables}
        cookie = self.login("reporting-admin")
        before = snapshot()
        for metric in ("overview", "signed", "coe", "grant", "refusal", "university", "guardian", "guardian_fees",
                       "commission_claimed", "commission_received", "commission_available", "trend"):
            self.report("/reports?metric=" + metric, cookie)
        self.assertEqual(before, snapshot())

    def test_personal_preset_saved_reloaded_and_private(self):
        admin = self.login("reporting-admin")
        viewer = self.login("reporting-viewer")
        html = self.report("/reports?metric=signed&start=2025-12-01&end=2025-12-31", admin)
        token = re.search(r'<form method="post" action="/reports/preferences"><input type="hidden" name="csrf" value="([^"]+)"', html)[1]
        form = {"name": "December intake fixture", "metric": "signed", "start": "2025-12-01", "end": "2025-12-31"}
        self.assertEqual(403, self.request("/reports/preferences", form=dict(form, csrf="bad"), cookie=admin)[0])
        status, headers, _ = self.request("/reports/preferences", form=dict(form, csrf=token), cookie=admin)
        self.assertIn(status, {302, 303})
        html = self.report(headers["Location"], admin)
        self.assertIn("December intake fixture", html)
        self.assertNotIn("December intake fixture", self.report("/reports", viewer))
        with sqlite3.connect(DATABASE.as_uri() + "?mode=ro", uri=True) as db:
            db.execute("PRAGMA query_only=ON")
            self.assertEqual(1, db.execute(
                "SELECT count(*) FROM system_settings WHERE key LIKE 'business_reporting_saved:%'"
            ).fetchone()[0])
            self.assertEqual(3, db.execute("SELECT count(*) FROM students").fetchone()[0])


if __name__ == "__main__":
    unittest.main()
