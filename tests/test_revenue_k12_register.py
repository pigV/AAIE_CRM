from datetime import date
import sqlite3
import unittest

from revenue.k12_register import read_annual_register, read_register


class K12RegisterTests(unittest.TestCase):
    def setUp(self):
        self.connection = sqlite3.connect(":memory:")
        self.addCleanup(self.connection.close)
        self.connection.executescript("""
            CREATE TABLE schools(id INTEGER, international_tuition_fee_year_level TEXT,
                international_tuition_fee_amount TEXT, updated_at TEXT, international_tuition_fee_year TEXT,
                international_tuition_fee_currency TEXT);
            CREATE TABLE school_fees(id INTEGER, school_id INTEGER, source_type TEXT, source_url TEXT,
                year_level TEXT, amount TEXT, updated_at TEXT, fee_type TEXT,
                review_status TEXT, fee_year TEXT, currency TEXT);
            INSERT INTO schools VALUES(1,'Year 9','30000','2026-09-03','2026','AUD');
            CREATE TABLE students(student_id TEXT, deleted_at TEXT);
            CREATE TABLE student_school_enrolments(
                id INTEGER, student_id TEXT, school_id INTEGER, status TEXT,
                enrolment_role TEXT, start_date TEXT, end_date TEXT, year_level_snapshot TEXT);
            CREATE TABLE private_school_applications(student_id TEXT, school_id INTEGER,
                status TEXT, submitted_at TEXT);
            CREATE TABLE public_application_groups(id INTEGER, student_id TEXT, submitted_at TEXT);
            CREATE TABLE public_application_preferences(public_application_group_id INTEGER,
                school_id INTEGER, application_status TEXT);
            CREATE TABLE offer_received_events(student_id TEXT, school_id INTEGER, source_kind TEXT, received_at TEXT);
            INSERT INTO students VALUES ('A',NULL),('B',NULL),('C',NULL),('D',NULL),('X','2025-01-01');
            INSERT INTO student_school_enrolments VALUES
                (1,'A',1,'ended','historical','2023-02-01','2025-05-12','Year 8'),
                (2,'A',1,'active','current','2026-09-01',NULL,'Year 9'),
                (3,'B',1,'ended','historical','2024-07-01','2024-08-01','Year 2'),
                (4,'C',1,'active','upcoming','2027-02-01',NULL,'Year 7'),
                (5,'D',1,'ended','historical',NULL,NULL,NULL),
                (6,'X',1,'active','current','2025-02-01',NULL,'Year 7');
            INSERT INTO private_school_applications VALUES ('C',1,'offer_received','2026-08-01');
            INSERT INTO offer_received_events VALUES ('C',1,'private','2026-10-01'),('A',1,'private','2026-07-01');
        """)

    def read(self, **period):
        return read_register(self.connection, 1, today=date(2026, 12, 8), **period)

    def test_all_history_counts_people_once_and_excludes_upcoming_only(self):
        register = self.read()
        self.assertEqual(list(register["registered"]), ["A", "B", "D"])
        self.assertEqual(len(register["registered"]["A"]), 2)
        self.assertEqual(list(register["unregistered"]), ["C"])
        self.assertEqual(register["undated"], 1)

    def test_annual_count_uses_period_overlap(self):
        register = self.read(start=date(2024, 1, 1), end=date(2024, 12, 31))
        self.assertEqual(list(register["registered"]), ["A", "B"])
        self.assertEqual(register["undated"], 1)

    def test_gap_between_two_periods_is_not_enrolment(self):
        register = self.read(start=date(2025, 7, 1), end=date(2026, 8, 31))
        self.assertEqual(register["registered"], {})
        self.assertEqual(list(register["unregistered"]), ["C"])

    def test_annual_tuition_only_uses_grade_confirmed_for_that_year(self):
        matching = read_annual_register(self.connection, 1, year=2026, today=date(2026, 12, 8))
        tuition = matching["registered"]["A"][0]["tuition"]
        self.assertEqual(tuition["cents"], 3000000)
        earlier = read_annual_register(self.connection, 1, year=2024, today=date(2026, 12, 8))
        self.assertEqual(earlier["registered"]["A"][0]["tuition"]["status"], "grade_required")
