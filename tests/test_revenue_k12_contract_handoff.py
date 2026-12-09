from datetime import date
import unittest

from revenue.commission_billing_target import CommissionBillingTarget
from revenue.institution_commission_draft import _digest
from revenue.institution_commission_draft_views import render_workflow
from revenue.k12_annual import wait_until
from revenue.school_contract_pages import render_fee_source_notices, render_payer_billing_details
from tests import test_revenue_institution_invoice as base


class ContractHandoffTests(base.RevenueDatabaseFixture, unittest.TestCase):
    def test_contract_recipient_is_visible_but_requires_separate_billing_confirmation(self):
        workflow, original_terms = base.InstitutionInvoiceTests.seed_school(self)
        analysis = {
            "profile": "standard",
            "status": "read",
            "fields": {"invoice_email": {"value": "suggested@school.example.test", "sources": []}},
        }
        page = render_workflow(workflow, "csrf", "test", analysis=analysis)
        self.assertIn('name="invoice_email"', page)
        self.assertIn('value="suggested@school.example.test"', page)
        self.assertIn('name="commencement_days"', page)
        self.assertIn('name="registration_required"', page)
        terms = workflow.confirm({
            "analysis_revision": _digest(analysis), "reviewed": "1", "standard": "10",
            "school_name": original_terms["payer"], "start": original_terms["start"], "end": original_terms["end"],
            "gst": "none", "tuition_period": "first_year", "payment_days": "15",
            "conditions": "确认开学、当年注册及历史申领情况",
            "invoice_email": "confirmed@school.example.test", "commencement_days": "30",
            "registration_required": "1",
        }, analysis, "confirm-contract-recipient")
        self.assertEqual(terms["invoice_email"], "confirmed@school.example.test")
        self.assertEqual(terms["commencement_days"], 30)
        self.assertTrue(terms["registration_required"])
        self.assertEqual(wait_until(terms, date(2026, 2, 1), date(2026, 2, 1)), date(2026, 3, 3))
        target = CommissionBillingTarget(workflow.repo, workflow.pilot, workflow.target,
                                         {"active": [], "confirmed": [(None, None, workflow.uid)]}, 1,
                                         mail_mode="mock")
        suggested = target.settings()
        self.assertEqual(suggested["contract_recipient"], "confirmed@school.example.test")
        self.assertEqual(suggested["recipient"], "")
        self.assertFalse(suggested["verified"])
        self.assertFalse(suggested["enabled"])
        form = render_payer_billing_details("/billing", {}, suggested, "csrf", "test", simulation=True)
        self.assertIn("合同所列收票邮箱", form)
        self.assertIn('value="confirmed@school.example.test"', form)
        saved = target.save({
            "billing_name": "TEST billing", "address_line_1": "1 Example Street",
            "recipient": "billing@school.example.test", "verified": "1",
            "settings_revision": "", "billing_revision": "",
        }, "separate-billing-review")
        self.assertTrue(saved["verified"])
        self.assertFalse(saved["enabled"])
        self.assertEqual(target.settings()["recipient"], "billing@school.example.test")
        self.assertEqual(target.settings()["contract_recipient"], "confirmed@school.example.test")

    def test_missing_official_source_has_its_own_message(self):
        page = render_fee_source_notices([{"school": "Example", "year": 2027, "status": "missing_source"}])
        self.assertIn("尚无已核实的官网学费来源", page)
