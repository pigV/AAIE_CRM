"""Public collection channels remain independent, including under HTTP 403."""
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from school_rankings import migrate, official, official_fetch, school_pages
from school_rankings.school_import import extract, import_page


class PublicChannels(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        migrate(self.db)

    def test_policy_failure_records_step_without_requesting_data(self):
        calls = []
        def deny(url):
            calls.append(url)
            raise ValueError("HTTP 403")
        official_fetch.collect(self.root, [], deny)
        official.process(self.db, self.root, False)
        self.assertEqual(len(calls), 2)
        self.assertTrue(all(u.endswith("/robots.txt") for u in calls))
        states = official.channel_report(self.db, self.root)
        for entry in states.values():
            self.assertEqual(entry["official"]["status"], "Blocked")
            self.assertIn("robots.txt", entry["official"]["detail"])
            self.assertIn("403", entry["official"]["detail"])
            self.assertIsNone(entry["approved"])
            self.assertEqual(entry["schools"], [])

    def test_index_and_school_failures_are_distinct(self):
        def get(url):
            if url.endswith("/robots.txt"):
                return b"User-agent: *\nAllow: /"
            raise ValueError("HTTP 403")
        plan = [["12345678-1234-1234-1234-123456789012", 2025]]
        act, qld = official_fetch.collect(self.root, plan, get, lambda _: None)
        self.assertIn("索引", act["step"])
        self.assertIn("校级页面", qld["step"])
        self.assertEqual(qld["records"], [])

    def test_workbook_403_not_a_successful_index_refresh(self):
        def get(url):
            if url.endswith("/robots.txt"):
                return b"User-agent: *\nAllow: /"
            if url == official_fetch.BSSS:
                return (b'<a href="/__data/assets/excel_doc/0123/123456/'
                        b'2025_public_certification_data.xlsx">2025 Public Certification Data</a>')
            raise ValueError("HTTP 403")
        act, _ = official_fetch.collect(self.root, [], get, lambda _: None)
        self.assertEqual(act["step"], "BSSS 2025 工作簿")
        self.assertEqual(act["records"], [])

    def test_no_promotion_of_archived_or_school_data(self):
        school = school_pages.SITES["genesis"][4] + " · 2025"
        for label, stamp, status in [(official_fetch.QCAA + " · 官方采集", "2026-12-21", "Blocked"),
                                     (official_fetch.QCAA + " · 核准原件", "2026-12-20", "Checked"),
                                     (school, "2026-12-20", "Pending"), (school, "2026-12-21", "Checked")]:
            self.db.execute("insert into runs values(NULL,?,'QLD',?,'',?,'',NULL)", (label, stamp, status))
        data = official.channel_report(self.db, self.root)["QLD"]
        self.assertEqual(data["official"]["status"], "Blocked")
        self.assertEqual(data["approved"]["stamp"], "2026-12-20")
        self.assertEqual([x["status"] for x in data["schools"]], ["Checked"])
        self.assertEqual(json.loads((self.root / "channel-status.json").read_bytes())["QLD"], data)
        self.assertFalse(self.db.execute("select 1 from facts").fetchone())

    def test_stop_denied_host_only(self):
        calls = []
        def get(url):
            calls.append(url)
            if url.endswith("/robots.txt"):
                return b"User-agent: *\nAllow: /"
            if "genesis" in url:
                raise ValueError("HTTP 403")
            return b"<title>Carey Baptist College</title>"
        pages = [(k,y,school_pages.SITES[k][4]) for k,y in
                 [("genesis",2025), ("genesis",2026), ("carey",2025)]]
        with patch.object(school_pages, "targets", return_value=pages), patch.object(school_pages.time, "sleep"):
            school_pages.collect(self.root, get)
        receipts = json.loads((self.root / "school-receipt.json").read_bytes())
        self.assertEqual(len(calls), 4)
        self.assertIn("sha256", receipts[2])
        for item in receipts[:2]:
            self.assertEqual(import_page(self.db, item, self.root)[0], "Blocked")
            self.assertEqual(item["step"], "校方成绩页")

    def test_western_scope_and_units(self):
        page = (b"<title>Secondary - Carey Baptist College</title>Harrisdale WACE Results 2025 "
                b"Median ATAR 86.6% Highest ATAR 99.05% ATAR students above 90 41.6% "
                b"Achieved WACE graduation 95.8% Course Information Handbook")
        self.assertEqual(extract("carey", 2025, page), {"ATAR >90%":41.6, "WACE completion":95.8})
        self.assertEqual(extract("carey", 2026, page), {})
        with self.assertRaises(ValueError):
            extract("carey", 2025, page + b" WACE Results 2024")

    def test_christ_church_highest_does_not_cross_years(self):
        page = (b"<title>Christ Church Grammar School</title>THE 2026 cohort has performed well, "
                b"achieving a median ATAR of 93.30 . The highest ATAR achieved was 99.95 .")
        self.assertEqual(extract("christ", 2026, page), {"Median ATAR":93.3, "Highest ATAR":99.95})
        self.assertNotIn("Highest ATAR", extract("christ", 2026, page.replace(b"The highest", b"2025 The highest")))
        with self.assertRaises(ValueError):
            extract("christ", 2026, page.replace(b"99.95", b"88.45"))

    def test_genesis_uses_heading_not_url(self):
        page = (b"<title>Year 12 ATAR Results</title>Genesis Christian College"
                b"<div><h4>Congratulations to the Class of 2025!</h4><ul>"
                b"<li>17% of students achieved an ATAR above 95</li>"
                b"<li>38% of students achieved an ATAR above 90</li></ul></div>")
        self.assertEqual(extract("genesis", 2025, page), {"ATAR >95%":17, "ATAR >90%":38})
        self.assertEqual(extract("genesis", 2026, page), {})
        with self.assertRaises(ValueError):
            extract("genesis", 2025, page.replace(b"38%", b"8%"))
        with self.assertRaises(ValueError):
            extract("genesis", 2025, page.replace(b"<ul>", b"2024<ul>"))

    def test_marist_ignores_lower_bounds(self):
        page = (b"<title>High Achievers from 2025 | Marist College Canberra</title>"
                b"<ul><li>15.2 % of tertiary students achieved an ATAR over 95.</li>"
                b"<li>Over 55% of tertiary students achieved an ATAR over 90.</li></ul>"
                b"Our median ATAR was 81.75.")
        self.assertEqual(extract("marist", 2025, page), {"Median ATAR":81.75, "ATAR >95%":15.2})
        self.assertEqual(extract("marist", 2026, page), {})

    def test_somerville_dated_summary(self):
        page = (b"<title>Academic Performance - Somerville House</title>"
                b"The 2025 Year 12 cohort achieved a median ATAR of 91.6")
        self.assertEqual(extract("somerville_summary", 2025, page), {"Median ATAR":91.6})
        self.assertEqual(extract("somerville_summary", 2026, page), {})
        with self.assertRaises(ValueError):
            extract("somerville_summary", 2025, page + b" " + page)
