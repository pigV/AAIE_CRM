from datetime import date
import unittest

from revenue.k12_annual import annual_amount, historic_gate, term_covers, wait_until


class AnnualRulesTest(unittest.TestCase):
    def test_old_annual_record_requires_explicit_no_previous_claim(self):
        self.assertTrue(historic_gate(2025, date(2026, 12, 9), ""))
        self.assertTrue(historic_gate(2025, date(2026, 12, 9), "paid"))
        self.assertFalse(historic_gate(2025, date(2026, 12, 9), "unclaimed"))

    def test_first_year_contract_does_not_cover_continuing_year(self):
        terms = {"period": "first_year", "start": "2025-01-01", "end": "2027-12-31"}
        self.assertFalse(term_covers(terms, date(2026, 2, 1), date(2027, 2, 1), 2027))
        self.assertTrue(term_covers(terms, date(2026, 2, 1), date(2026, 2, 1), 2026))

    def test_part_year_uses_reviewed_fraction_and_contract_gst(self):
        result = annual_amount(3450000, 5000, 1750, "exclusive")
        self.assertEqual(result, {"tuition_cents": 1725000, "net_cents": 301875,
                                  "gst_cents": 30188, "gross_cents": 332063})

    def test_confirmed_waiting_days_override_the_original_wording(self):
        terms = {"conditions": "Student commenced at least 90 days ago.", "commencement_days": 30}
        self.assertEqual(wait_until(terms, date(2026, 10, 1), date(2026, 10, 8)), date(2026, 10, 31))

    def test_known_waiting_period_uses_actual_commencement_in_first_year(self):
        terms = {"conditions": "A claim requires the student to have commenced at least 30 days ago and a school registration certificate."}
        self.assertEqual(wait_until(terms, date(2026, 10, 1), date(2026, 10, 8)), date(2026, 10, 31))
        self.assertIsNone(wait_until({"conditions": "Confirm conditions manually"}, date(2026, 10, 1), date(2026, 10, 8)))
