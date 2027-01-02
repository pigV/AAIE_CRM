"""Exercise the complete synthetic CRM schema without substituting tuition or reservations."""
import unittest
from datetime import date
from unittest.mock import patch

from tests import test_coe_deferral_invoice_flow as fixture
from revenue.commission_invoice_review import withdraw
from revenue.institution_commission_draft import _digest
from revenue.k12_annual import save_review


class ReviewedCommissionFlow(unittest.TestCase):
    def test_withdrawal_releases_only_once_and_annual_review_uses_verified_grade(self):
        self._check_reviewed_draft("100")

    def test_partial_year_uses_reviewed_tuition_once_through_draft(self):
        self._check_reviewed_draft("50")

    def _check_reviewed_draft(self, portion):
        student = fixture.CoeDeferralInvoiceFlow()
        self.addCleanup(student.doCleanups)
        student.setUp()
        _, original = student.seed()
        with student.db.transaction() as db:
            workflow = student.workflow(db)
            terms = workflow.terms()

            def eligible():
                return [row for row in workflow.candidates(terms) if row.get("uid")]

            self.assertFalse(eligible())
            saved = withdraw(workflow, original, "Synthetic correction", "withdraw-once")
            self.assertEqual(saved, withdraw(workflow, original, "Synthetic correction", "withdraw-once"))
            self.assertEqual(eligible()[0]["gross_cents"], 180000)
            db.execute("""INSERT INTO student_school_enrolments(
                student_id, school_id, school_name_snapshot, enrolment_role, start_date, year_level_snapshot,
                application_cycle_id, created_by, created_at, updated_by, updated_at, confirmed_by, confirmed_at, confirmation_reason)
                VALUES(?,?,?,'current',?,'Year 10',?,1,?,1,?,1,?,'verified')""",
                       (student.sid, student.school_id, student.school, student.old_start, student.cycle,
                        student.stamp, student.stamp, student.stamp))
            with patch("revenue.k12_annual.today_local", return_value=date(2025, 12, 12)):
                self.assertFalse(eligible())
                form = dict(component=student.component, annual_day=student.old_start, grade="Year 10",
                            portion=portion, tier="standard", eligible="1", reference="Synthetic school enrolment")
                save_review(workflow, dict(form, grade="Year 9"), terms, "wrong-grade")
                self.assertFalse(eligible())
                save_review(workflow, form, terms, "right-grade")
                row, = eligible()
                self.assertEqual(row["commission_year"], 2025)
                self.assertEqual(row["tuition_review"]["cents"], 1_800_000)
                self.assertEqual(row["tuition_cents"], 1_800_000)
                self.assertEqual(row["rate_basis_points"], 1000)
                self.assertEqual(row["gross_cents"], 180_000)
                revision = _digest([row["revision"]])
                draft = workflow.create_invoice_draft([row["uid"]], revision, terms, "replacement")
                self.assertNotEqual(original, draft["uid"])
                self.assertEqual(draft["lines"][0]["gross_cents"], 180_000)
                self.assertFalse(eligible())
                with self.assertRaises(ValueError):
                    workflow.create_invoice_draft([row["uid"]], revision, terms, "duplicate")
            self.assertEqual(db.execute("SELECT count(*) FROM revenue_invoices").fetchone()[0], 0)
