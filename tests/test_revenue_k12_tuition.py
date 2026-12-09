import sqlite3
import unittest

from revenue.k12_tuition import resolve_annual_tuition


class AnnualTuitionTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE schools(id INTEGER PRIMARY KEY, international_tuition_fee_amount TEXT,
                international_tuition_fee_year TEXT, international_tuition_fee_currency TEXT,
                international_tuition_fee_year_level TEXT, updated_at TEXT);
            INSERT INTO schools VALUES(1,'27000','2027','AUD','Year 6','2026-09-01');
            CREATE TABLE school_fees(id INTEGER PRIMARY KEY, school_id INTEGER, source_type TEXT,
                source_url TEXT, review_status TEXT, fee_type TEXT, year_level TEXT, amount TEXT,
                currency TEXT, fee_year TEXT, updated_at TEXT);
            INSERT INTO school_fees VALUES
                (1,1,'manual','','Confirmed','Tuition','Year 8','30000','AUD','2027','2026-11-01'),
                (2,1,'official_school_website','https://example.test/fees','Confirmed','Tuition','Year 7–9',
                 '34,500','AUD','2027','2026-12-01'),
                (3,1,'official_school_website','https://example.test/fees','Confirmed','Application Fee','Year 8',
                 '500','AUD','2027','2026-12-01'),
                (4,1,'manual','','Confirmed','International Student Fee','Year 10','39000','AUD','2027','2026-11-01');
        """)

    def test_verified_website_tuition_for_the_students_grade_wins(self):
        result = resolve_annual_tuition(self.db, 1, 2027, "Year 8")
        self.assertEqual((result["cents"], result["source_type"], result["fee_id"]),
                         (3450000, "official_school_website", 2))

    def test_manual_fallback_still_needs_same_year_and_grade(self):
        result = resolve_annual_tuition(self.db, 1, 2027, "Year 10")
        self.assertEqual((result["cents"], result["source_type"]), (3900000, "manual"))
        self.assertEqual(resolve_annual_tuition(self.db, 1, 2028, "Year 10")["status"], "missing")

    def test_conflicting_official_rows_require_review(self):
        self.db.execute("""INSERT INTO school_fees VALUES
            (5,1,'official_school_website','https://example.test/other','Confirmed','Tuition',
             'Year 8','36000','AUD','2027','2026-12-02')""")
        self.assertEqual(resolve_annual_tuition(self.db, 1, 2027, "Year 8")["status"], "conflict")

    def test_uses_the_existing_school_library_manual_fields(self):
        result = resolve_annual_tuition(self.db, 1, 2027, "Year 6")
        self.assertEqual((result["cents"], result["source_type"]), (2700000, "manual"))
