"""Exercise annual history, December source refresh and signed settlement together."""
from datetime import date
from email import policy
from email.parser import BytesParser
from pathlib import Path
import re
from unittest.mock import patch

from revenue.data_invoice_storage import InvoicePDFStore
from revenue.institution_commission_draft import _digest
from revenue.institution_commission_draft_views import render_workflow
from revenue.institution_invoice import InstitutionInvoice
from revenue.k12_annual import save_review
from revenue.k12_contract_notices import claim_notices
from revenue.k12_fee_refresh import refresh
from revenue.school_commission_overview import SchoolCommissionOverview
from revenue.school_contract_pages import confirmed_contracts
from revenue.school_invoice_mail import dispatch_next, mail_status
from revenue.uploads import stage_revenue_upload
from tests import test_revenue_institution_invoice as base


class AnnualInvoiceFlow(base.RevenueDatabaseFixture, base.unittest.TestCase):
    def test_annual_history_refresh_signature_and_two_payments(self):
        workflow, terms = base.InstitutionInvoiceTests.seed_school(self, reviewed=False)
        db = workflow.db
        db.executescript("""
            ALTER TABLE student_school_enrolments ADD COLUMN end_date TEXT;
            ALTER TABLE student_school_enrolments ADD COLUMN year_level_snapshot TEXT;
            CREATE TABLE school_fees(id INTEGER PRIMARY KEY, school_id INTEGER, source_name TEXT,
                  source_type TEXT, source_url TEXT, fetched_at TEXT, review_status TEXT, fee_type TEXT,
                  year_level TEXT, amount TEXT, currency TEXT, fee_year TEXT, raw_text TEXT,
                  notes TEXT, created_at TEXT, updated_at TEXT);
            ALTER TABLE schools ADD COLUMN international_tuition_fee_amount TEXT;
            ALTER TABLE schools ADD COLUMN international_tuition_fee_year TEXT;
            ALTER TABLE schools ADD COLUMN international_tuition_fee_year_level TEXT;
            ALTER TABLE schools ADD COLUMN international_tuition_fee_currency TEXT;
            ALTER TABLE schools ADD COLUMN updated_at TEXT;
            UPDATE schools SET international_tuition_fee_amount='30000',
                international_tuition_fee_year='2026', international_tuition_fee_year_level='Year 8',
                international_tuition_fee_currency='AUD', updated_at='2025-09-01' WHERE id=16;
            INSERT INTO student_school_enrolments(id,student_id,school_id,status,enrolment_role,start_date,
                                                     end_date,year_level_snapshot,application_cycle_id)
                VALUES(123,'TEST-VIC-PRIVATE',16,'ended','historical','2026-09-01','2026-11-30','Year 8',123);
            UPDATE cycle_final_acceptances SET acceptance_status='superseded' WHERE id=123;
            UPDATE revenue_enrolment_components SET status='completed' WHERE id=123;
        """)
        account = workflow.save_invoice_billing({
            "billing_name": "Test school finance", "address_line_1": "10 Test Street",
            "recipient": "accounts@school.example.test", "verified": "1", "enabled": "1",
            "billing_revision": "", "settings_revision": "",
        }, "k12-annual-billing", allow_auto_mail=True)
        self.assertTrue(account["verified"])
        review = {"component":"state-component-123","annual_day":"2026-09-01","grade":"Year 8",
                  "portion":"100","tier":"standard","eligible":"1","reference":"Synthetic school registration",
                  "history":""}

        def candidates():
            return [r for r in workflow.candidates(terms) if r.get("uid")]

        register = confirmed_contracts(db, workflow.pilot, 1)
        overview = SchoolCommissionOverview(db, workflow.pilot, 1, can_view_claims=True)

        def assert_invoice_status(draft, service, label):
            history = render_workflow(workflow, "csrf", "status-check", terms=terms)
            pattern = rf'\?invoice={re.escape(draft["uid"])}">[^<]+ · {label}</a>'
            self.assertRegex(history, pattern)
            detail = render_workflow(workflow, "csrf", "status-check", terms=terms, invoice=draft,
                                     formal_authority=service.view())
            self.assertIn(f"<h3>发票状态：{label}</h3>", detail)

        url = "https://school.example.test/fees.pdf"
        with patch("revenue.k12_annual.today_local", return_value=date(2027, 1, 3)):
            save_review(workflow, review, terms, "k12-review-open")
            self.assertFalse(candidates())
            self.assertEqual(claim_notices(register, overview.read), [])
            save_review(workflow, {**review,"history":"paid"}, terms, "k12-review-paid")
            self.assertFalse(candidates())
            self.assertEqual(claim_notices(register, overview.read), [])
            save_review(workflow, {**review,"history":"unclaimed"}, terms, "k12-review-available")
            self.assertFalse(candidates())
            self.confirm_amount("state-component-123", 3000000, workflow.uid, terms["revision"], basis="catalog")
            row, = candidates()
            self.assertEqual((row["commission_year"],row["grade"],row["gross_cents"]), (2026,"Year 8",300000))
            target = ("school", 16)
            self.assertEqual([(n["target"], n["students"]) for n in claim_notices(register, overview.read)],
                             [(target, 1)])
            claims = overview.read(target, register[target], view="claimable")
            student, = claims["rows"]
            self.assertEqual((student["id"], student["sources"]), ("TEST-VIC-PRIVATE", "历史在读"))
            self.assertEqual([project["uid"] for project in student["projects"]], [row["uid"]])
            current_roster = overview.read(target, register[target], view="all")
            self.assertNotIn("TEST-VIC-PRIVATE", [student["id"] for student in current_roster["rows"]])
            draft = workflow.create_invoice_draft([row["uid"]],_digest([row["revision"]]),terms,"k12-draft")
            self.assertEqual(claim_notices(register, overview.read), [])

            # A separate schedule clock demonstrates the December next-year publication.
            failed, = refresh(workflow.repo,today=date(2025,12,1),sources={16:url},
                              fetch=lambda _: "2025 Domestic fees",actor=1,simulation=True)
            self.assertEqual(failed["status"],"pending_publication")
            self.assertFalse(refresh(workflow.repo,today=date(2025,12,2),sources={16:url},
                                     fetch=self.fail,actor=1,simulation=True))
            refreshed, = refresh(workflow.repo,today=date(2025,12,8),sources={16:url},actor=1,simulation=True,
                                  fetch=lambda _: "2026 International Student Fees Year Level Year 8 Annual Tuition Fee $34,500")
            self.assertEqual(refreshed["status"],"updated")

            self.confirm_amount("state-component-123", 3450000, workflow.uid, terms["revision"], basis="catalog")
            self.assertTrue(workflow.draft_needs_repreview(draft, terms))
            initial = InstitutionInvoice(workflow,draft,rehearsal=True,payer_mail=True)
            with self.assertRaisesRegex(ValueError,"已变更"):
                initial.issue(initial.preview_token())
            draft = workflow.repreview_invoice(draft["uid"],terms["revision"],"k12-repreview")
            self.assertEqual(draft["gross_cents"],345000)
            folder = self.database_path.parent/"invoices"
            folder.mkdir(mode=0o700)
            info = folder.stat()
            store = InvoicePDFStore(folder,info.st_dev,info.st_ino,b"k"*32)
            invoice_service = InstitutionInvoice(workflow,draft,rehearsal=True,payer_mail=True)
            with patch("revenue.authority_formal.configured_invoice_store",return_value=store), \
                 patch("revenue.authority_formal._today",return_value="2027-01-03"):
                assert_invoice_status(draft, invoice_service, "草稿")
                token = invoice_service.preview_token()
                invoice = invoice_service.issue(token)
                self.assertEqual(invoice,invoice_service.issue(token))
                pdf = invoice_service.pdf(invoice["uid"])
                assert_invoice_status(draft, invoice_service, "已签发")
            lines = " ".join(page.extract_text() for page in base.PdfReader(base.BytesIO(pdf)).pages)
            for fragment in ("2026","Year 8","34,500.00","Commission 10%"):
                self.assertIn(fragment,lines)
            self.assertFalse(candidates())
            self.assertEqual(claim_notices(register, overview.read), [])

        with patch("revenue.school_invoice_mail.read_invoice_pdf", return_value=pdf):
            dispatch_next(workflow.repo,self.database_path.parent,lambda _: True,
                          mock_writable_mount=Path("/Volumes/Data"))
        mailbox = self.database_path.parent/"school-invoice-test-mailbox"
        email = BytesParser(policy=policy.default).parsebytes((mailbox/(invoice["uid"]+".eml")).read_bytes())
        self.assertEqual(next(email.iter_attachments()).get_payload(decode=True),pdf)
        self.assertEqual(mail_status(db,invoice["uid"])["status"],"sent")
        staged = stage_revenue_upload(None,base.ToorakSettlementTests().evidence("Synthetic bank receipt"),
                                      {".pdf"},encrypted_store=store)
        with patch("revenue.toorak_settlement._today",return_value="2027-01-05"):
            invoice_service.delivery(None,invoice["uid"],"2027-01-03",staged,15)
            first = invoice_service.record_payment(invoice["uid"],invoice["entity_id"],120000,"2027-01-04","TEST-1200",staged)
            self.assertEqual(first["outstanding_cents"],225000)
            assert_invoice_status(draft, invoice_service, "部分到账")
            second = invoice_service.record_payment(invoice["uid"],invoice["entity_id"],225000,"2027-01-05","TEST-2250",staged)
            self.assertEqual(second["outstanding_cents"],0)
            assert_invoice_status(draft, invoice_service, "已付清")
            detail = invoice_service.detail(invoice["uid"])["settlement"]
            self.assertEqual((detail["received_cents"],detail["fully_received_on"]),(345000,"2027-01-05"))
            self.assertEqual([120000,225000],[p["invoice_cents"] for p in detail["payments"]])
            invoice_service.reconcile(None,invoice["uid"],True)
            self.assertEqual(invoice_service.detail(invoice["uid"])["settlement"]["status"],"reconciled")
            assert_invoice_status(draft, invoice_service, "已付清")
        self.assertEqual(db.execute("SELECT count(*) FROM revenue_invoices").fetchone()[0],1)
