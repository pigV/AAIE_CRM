from datetime import date
import unittest

from revenue.k12_contract_notices import claim_notices, expiry_notices
from revenue.school_commission_pilot import PilotPolicy


class ContractNoticeTests(unittest.TestCase):
    def setUp(self):
        self.target = ("authority", "NSW")
        self.register = {
            self.target: {"name": "NSW", "periods": [("2026-03-12", "2026-12-31")]},
            ("provider", 5): {"name": "Provider", "periods": [("2026-01-01", "2026-12-31")]},
        }

    def test_reminder_window_changes_without_duplicating_the_contract(self):
        for today, expected in [
            (date(2026, 10, 1), None), (date(2026, 10, 2), 90), (date(2026, 12, 8), 30),
            (date(2026, 12, 24), 7), (date(2026, 12, 31), 7), (date(2027, 1, 1), 0),
        ]:
            with self.subTest(today=today):
                rows = expiry_notices(self.register, today)
                self.assertEqual([row["threshold"] for row in rows], [] if expected is None else [expected, expected])
                self.assertCountEqual([r["target"] for r in rows], [] if expected is None else self.register)

    def test_provider_renewal_and_duplicate_period_are_independent(self):
        periods = self.register[("provider", 5)]["periods"]
        periods.append(periods[0])
        day = date(2026, 12, 24)
        self.assertEqual(len(expiry_notices(self.register, day)), 2)
        periods.append(("2027-01-01", "2027-12-31"))
        self.assertEqual([r["target"] for r in expiry_notices(self.register, day)], [self.target])

    def test_confirmed_contiguous_renewal_resolves_reminder(self):
        self.register[self.target]["periods"].append(("2027-01-01", "2027-12-31"))
        self.assertEqual([r["target"] for r in expiry_notices(self.register, date(2026, 12, 24))], [("provider", 5)])

    def test_future_contract_with_gap_leaves_existing_expiry_pending(self):
        self.register[self.target]["periods"].append(("2027-02-01", "2027-12-31"))
        rows = expiry_notices(self.register, date(2027, 1, 1))
        self.assertCountEqual([row["target"] for row in rows], self.register)

    def test_reminders_only_for_the_designated_admin(self):
        policy = PilotPolicy(enabled=True, stage="settlement", admin_ids=(7, 8), reminder_user_id=7)
        self.assertTrue(policy.allows({"id": 7, "role_name": "Admin"}, "reminders"))
        self.assertFalse(policy.allows({"id": 8, "role_name": "Admin"}, "reminders"))
        self.assertFalse(policy.allows({"id": 7, "role_name": "Consultant"}, "reminders"))
        self.assertFalse(PilotPolicy(admin_ids=(7,)).allows({"id": 7, "role_name": "Admin"}, "reminders"))

    def test_only_current_unclaimed_k12_students_make_a_reminder(self):
        register = {
            ("school", 1): {"name": "Example Primary"},
            ("authority", "VIC"): {"name": "VIC"},
            ("provider", 5): {"name": "Provider"},
        }
        eligible = {("school", 1): 2, ("authority", "VIC"): None, ("provider", 5): 7}
        notices = claim_notices(register, lambda key, _: {"claimable": eligible[key]})
        self.assertEqual(notices, [{"target": ("school", 1), "school": "Example Primary", "students": 2}])
