from datetime import date
import unittest

from revenue.k12_fee_refresh import december_window, parse_annual_fee


class FeeRefreshTests(unittest.TestCase):
    def test_schedule_retries_each_week_in_melbourne_december(self):
        self.assertIsNone(december_window(date(2026, 11, 30)))
        for day, scheduled in [(1, 1), (7, 1), (8, 8), (15, 15), (22, 22), (31, 29)]:
            self.assertEqual(december_window(date(2026, 12, day)), (2027, f"2026-12-{scheduled:02d}"))

    def test_rows_require_explicit_international_year_and_balanced_columns(self):
        text = "2027 International Student Fees Year Level Year 7 Year 8 Annual Tuition Fee $32,000 $34,500"
        self.assertEqual(parse_annual_fee(text, 2027), {"Year 7": 3200000, "Year 8": 3450000})
        self.assertEqual(parse_annual_fee(text, 2026), {})
        self.assertEqual(parse_annual_fee(text.replace("$34,500",""), 2027), {})
        self.assertEqual(parse_annual_fee(text.replace("International","Domestic"), 2027), {})

    def test_peninsula_table_excludes_compulsory_charges_and_instalments(self):
        text = """FEE STATEMENT 2027
INTERNATIONAL STUDENTS
Tuition fees for International Students in 2027 are:
YEAR LEVEL ANNUAL TUITION
ANNUAL COMPULSORY CHARGES**
TOTAL INSTALMENTS x 2
Year 7 $45,150 $2,390 $47,540 $23,770
Year 8 $45,150 $3,450 $48,600 $24,300
Year 9 $47,333 $3,035 $50,368 $25,184
Year 10 $47,333 $1,252 $48,585 $24,292
Year 11 $47,333 $1,240 $48,573 $24,286
Year 12 $47,333 $1,420 $48,753 $24,376
"""
        expected = {f"Year {grade}": 4515000 if grade <= 8 else 4733300 for grade in range(7, 13)}
        self.assertEqual(parse_annual_fee(text, 2027), expected)
        self.assertEqual(parse_annual_fee(text, 2026), {})
        self.assertEqual(parse_annual_fee(text.replace("in 2027 are:", "in 2026 are:"), 2027), {})
        self.assertEqual(parse_annual_fee(text.replace("ANNUAL TUITION", "ANNUAL COMBINED"), 2027), {})
        self.assertEqual(parse_annual_fee(text.replace("$47,540", "$48,540"), 2027), {})
        self.assertEqual(parse_annual_fee(text.replace("Year 8", "Year 7"), 2027), {})

    def test_toorak_table_excludes_boarding_and_requires_all_year_levels(self):
        text = """SCHEDULE
INTERNATIONAL STUDENT
FEES AND CHARGES 2027

Year Level

Tuition
Resource &
Activity Levy
Annual
Charges
x2
Instalments
5 $46,440 $1,280 $47,720 $23,860
6 $46,440 $1,100 $47,540 $23,770
7 $49,265 $1,770 $51,035 $25,518
8 $49,265 $2,300 $51,565 $25,783
9 $54,220 $2,640 $56,860 $28,430
10 $54,220 $380 $54,600 $27,300
11 $54,220 $845 $55,065 $27,533
12 $54,220 $780 $55,000 $27,500
Boarding $44,325 - $44,325 $22,163
"""
        self.assertEqual(parse_annual_fee(text, 2027), {
            "Year 5": 4644000, "Year 6": 4644000, "Year 7": 4926500, "Year 8": 4926500,
            **{f"Year {grade}": 5422000 for grade in range(9, 13)},
        })
        self.assertEqual(parse_annual_fee(text.replace("12 $54,220", "13 $54,220"), 2027), {})
        self.assertEqual(parse_annual_fee(text.replace("INTERNATIONAL", "DOMESTIC"), 2027), {})
        self.assertEqual(parse_annual_fee(text + text.replace("$23,860", "$0"), 2027), {})

    def test_expired_direct_contract_does_not_qualify_for_next_year(self):
        import sqlite3
        from unittest.mock import patch
        from revenue.k12_fee_refresh import contracted_school_ids

        with sqlite3.connect(":memory:") as db:
            db.executescript("""
                CREATE TABLE revenue_contract_versions(contract_group_id,status,effective_from,effective_to);
                CREATE TABLE revenue_contract_groups(id,revenue_entity_id,contract_kind);
                CREATE TABLE revenue_entity_provider_links(revenue_entity_id,school_id,effective_to);
                CREATE TABLE revenue_audit_events(id,after_json,aggregate_uid,action);
                CREATE TABLE revenue_rule_snapshots(uid,source_rule_uid,canonical_json);
                CREATE TABLE revenue_documents(uid,document_kind);
                INSERT INTO revenue_contract_groups VALUES (1,1,'direct_commission'), (2,2,'direct_commission');
                INSERT INTO revenue_contract_versions VALUES
                    (1,'active','2025-01-01','2026-12-31'),(2,'active','2027-02-01','2027-12-31');
                INSERT INTO revenue_entity_provider_links VALUES (1,7,NULL), (2,8,NULL);
            """)
            with patch("revenue.k12_fee_refresh.school_commission_assignment", return_value={7: ("private", "VIC"), 8: ("private", "VIC")}):
                self.assertEqual(contracted_school_ids(db, date(2026, 12, 9), 2027, False), {8})
