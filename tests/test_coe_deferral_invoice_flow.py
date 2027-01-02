"""Run a synthetic CoE deferral through school commission review and invoice issuance."""
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

from pypdf import PdfReader

from coe_deferral import replacements
from offer_acceptance import accept_offer_document, ensure_canonical_offer_event
from revenue.commission_receivables import change_review
from revenue.commission_tuition import _source_rows, save_review, source_revision, student_components
from revenue.commission_tuition_views import render_review
from revenue.data_invoice_storage import InvoicePDFStore
from revenue.institution_commission_draft import InstitutionCommissionDraft, _digest
from revenue.institution_commission_draft_views import render_workflow
from revenue.institution_invoice import InstitutionInvoice
from revenue.invoice_templates import CommissionInvoiceTemplates
from revenue.repository import RevenueRepository
from revenue.school_commission_ownership import school_commission_claim_block
from revenue.school_commission_pilot import PilotPolicy
from revenue.school_contracts import SchoolCommissionContracts
from revenue.school_courses import confirm_existing_coe_courses
from revenue.services import RevenueService
from revenue.student_intake_tuition import accepted_offer_context, coe_first_year_reason
from revenue.uploads import stage_revenue_upload
from staging_environment import ACTIVE
from tests import test_coe_deferral as deferral_fixture
from tests.test_revenue_school_commission_formal import PROFILE
from workflow_offer_events import select_final_acceptance


class CoeDeferralInvoiceFlow(unittest.TestCase):
    def setUp(self):
        deferral_fixture.CoeDeferralTests.setUp(self)
        artifacts = TemporaryDirectory(prefix="coe-deferral-invoice-", dir=ACTIVE.root / "revenue_documents")
        self.addCleanup(artifacts.cleanup)
        self.artifacts = Path(artifacts.name)
        self.actor["can_manage_offer"] = True


    pdf = staticmethod(deferral_fixture.CoeDeferralTests.pdf)
    source = deferral_fixture.CoeDeferralTests.source
    upload = deferral_fixture.CoeDeferralTests.upload
    confirm = deferral_fixture.CoeDeferralTests.confirm
    course = "Secondary Year 10"
    old_start = "2025-10-06"
    new_start = "2026-02-09"
    actual_date = "2026-02-11"

    def stage(self, name, contents):
        return stage_revenue_upload(
            self.artifacts / "support", SimpleNamespace(filename=name, content_type="application/pdf", data=contents),
            {".pdf"},
        )

    def seed(self):
        original, self.original_file = self.source("COE", self.course)
        offer_file = self.student_root / "SYNTHETIC-OFFER.pdf"
        offer_file.write_bytes(self.pdf("SYNTHETIC ORIGINAL SCHOOL OFFER"))
        self.db.execute("UPDATE coe_oshc SET coe_start_date=? WHERE id=?", (self.old_start, original))
        with self.db.transaction() as db:
            db.execute("UPDATE students SET form_data_json=? WHERE student_id=?",
                       (json.dumps({"manual_application_intent": "initial"}), self.sid))
            db.execute("UPDATE users SET username='sonnyz' WHERE id=1")
            self.actor["username"] = "sonnyz"
            self.assertEqual(school_commission_claim_block(db, self.cycle, self.sid), "")
            city = db.execute("INSERT INTO school_cities(city_name,state) VALUES('Synthetic Invoice City','VIC')").lastrowid
            self.school_id = db.execute(
                """INSERT INTO schools(school_name,city_id,sector_key,school_type,state,created_at,updated_at)
                   VALUES(?,?,'private','Secondary','VIC',?,?)""",
                (self.school, city, self.stamp, self.stamp),
            ).lastrowid
            self.offer_id = db.execute(
                """INSERT INTO offers(student_id,school_name,offer_date,offer_status,offer_file_path,original_filename,
                          document_type,school_id,city_id,sector_key,classification_status,application_cycle_id,course_start_date,created_at)
                   VALUES(?,?,'2025-09-01','received',?,?,'Offer',?,?,'private','resolved',?,?,?)""",
                (self.sid, self.school, str(offer_file), offer_file.name, self.school_id, city,
                 self.cycle, self.old_start, self.stamp),
            ).lastrowid
            event = ensure_canonical_offer_event(db, self.offer_id, self.actor)
            accept_offer_document(db, self.sid, self.offer_id, self.actor, occurred_at=self.stamp)
            self.acceptance = select_final_acceptance(db, self.cycle, event, selected_at=self.stamp, actor_user_id=1)
            repo = RevenueRepository(db)
            service = RevenueService(repo)
            case = service.open_case(self.cycle, 1, "deferral-invoice-case")
            component = service.link_enrolment_component(
                case["uid"], "school", "final_acceptance", self.acceptance.id, 1, "deferral-invoice-component",
                final_acceptance_id=self.acceptance.id, coe_oshc_id=original,
            )
            self.component = component["uid"]
            old_evidence_id = self.record_tuition(db, original, self.original_file, self.old_start, 1_800_000)
            self.record_attendance(service, self.old_start, "old")
            issuer = service.create_revenue_entity("school", "SYNTHETIC Issuer", 1, "deferral-invoice-issuer")
            self.issuer_id = issuer["id"]
            editor = CommissionInvoiceTemplates(service, 1, "Admin", formal=True, entity_id=self.issuer_id)
            editor.save_profile(PROFILE, "deferral-profile", expected_uid="", approved=True)
            template = editor.save(editor.state()["layout"], "deferral-template")
            editor.publish(template["uid"], "", "deferral-template-publish")
            contracts = SchoolCommissionContracts(
                service, 1, "Admin", formal=True, contract_intake=True, school_id=self.school_id, entity_id=0,
                simulation=True, education_authorities=("VIC",),
            )
            contracts.register_school(self.school_id)
            proof = self.stage("SYNTHETIC-COMMISSION-CONTRACT.pdf",
                               self.pdf("SYNTHETIC CONTRACT - 10 PERCENT OF FIRST YEAR TUITION; NO GST"))
            self.contract_uid = contracts.upload_configurable_draft(
                self.school_id, proof, "deferral-test-contract", signed_confirmed=True,
            )["uid"]
            workflow = self.workflow(db)
            analysis = {"profile": "standard", "fields": {}, "status": "read"}
            terms = workflow.confirm(
                {"analysis_revision": _digest(analysis), "reviewed": "1", "standard": "10",
                 "school_name": self.school, "start": "2025-01-01", "end": "2027-12-31",
                 "gst": "none", "tuition_period": "first_year", "payment_days": "15",
                 "conditions": "SYNTHETIC first-year tuition after confirmed actual attendance"},
                analysis, "deferral-test-terms",
            )
            workflow.save_invoice_billing(
                {"billing_name": "SYNTHETIC Accounts", "address_line_1": "1 Test Street",
                 "recipient": "school@example.test", "verified": "1", "billing_revision": "", "settings_revision": ""},
                "deferral-test-billing",
            )
            workflow.confirm_student_evidence(
                {"component": self.component, "tier": "standard", "reference": "SYNTHETIC attendance proof", "eligible": "1"},
                terms, "deferral-test-evidence",
            )
            component, = student_components(db, self.sid)
            sources = _source_rows(db, component, 2025, "Year 10", "year_1")
            old_review = save_review(db, self.sid, True, 1, {
                "component": self.component, "fee_year": "2025", "grade": "Year 10", "period": "year_1",
                "effective_on": self.old_start, "contract": workflow.uid, "contract_revision": terms["revision"],
                "review_reason": "SYNTHETIC original tuition", "clause_reference": "SYNTHETIC Clause 1",
                "basis": "coe", "source_document": str(old_evidence_id), "reviewed": "1",
                "previous_revision": "", "source_revision": source_revision(component, sources),
                "idempotency_key": "deferral-original-tuition-reviewed",
            })
            self.assertEqual(old_review["cents"], 1_800_000)
            candidates = [row for row in workflow.candidates(terms) if row.get("uid")]
            self.assertEqual(len(candidates), 1, list(workflow.candidates(terms)))
            row = candidates[0]
            self.assertEqual(row["gross_cents"], 180_000)
            draft = workflow.create_invoice_draft(
                [row["uid"]], _digest([row["revision"]]), terms, "deferral-original-draft",
            )
        return original, draft["uid"]

    def workflow(self, db):
        pilot = PilotPolicy(entity_id=self.issuer_id, enabled=True, stage="invoicing", simulation=True,
                            contract_intake=True, education_authorities=("VIC",))
        return InstitutionCommissionDraft(RevenueRepository(db), pilot, self.contract_uid, 1)

    def record_tuition(self, db, coe_id, path, start, cents):
        evidence = self.stage(path.name, path.read_bytes())
        entry = {
            "course_kind": "main", "school_id": self.school_id, "offer_id": self.offer_id,
            "sector": "private", "course_name": self.course, "year": int(start[:4]),
            "grade": "Year 10", "cents": cents, "confirmed": True, "start_date": start,
            "reference": "SYNTHETIC CoE tuition in course block",
        }
        confirmation = confirm_existing_coe_courses(db, self.sid, coe_id, [entry], evidence, 1)["courses"][0]
        self.assertEqual(confirmation["component_uid"], self.component)
        evidence_id = db.execute(
            "SELECT evidence_document_id FROM revenue_tuition_facts WHERE uid=?", (confirmation["tuition_uid"],),
        ).fetchone()[0]
        return evidence_id

    def record_attendance(self, service, actual_date, version):
        proof = self.stage(f"SYNTHETIC-attendance-{version}.pdf", self.pdf(f"SYNTHETIC ATTENDANCE {actual_date}"))
        source = service.register_document(
            "school_actual_commencement_evidence", str(proof.path), proof.sha256, proof.mime_type,
            proof.size_bytes, "imported", 1, f"deferral-attendance-source-{version}",
        )
        return service.confirm_commencement(self.component, actual_date, 1, f"deferral-attendance-{version}", source["id"])

    def defer(self, old_coe):
        token = self.upload(old_coe, "COE", "COE")
        self.assertEqual(self.confirm(token, self.course, start=self.new_start)[2], "success")
        with self.db.read_snapshot() as db:
            new_id = replacements(db, self.sid)[(old_coe, "COE")]
            path = Path(db.execute("SELECT file_path FROM coe_oshc WHERE id=?", (new_id,)).fetchone()[0])
        self.assertTrue(path.is_file() and self.original_file.is_file())
        return new_id, path

    def make_store(self):
        folder = self.artifacts / "issued-invoices"
        folder.mkdir(mode=0o700)
        info = folder.stat()
        return InvoicePDFStore(folder, info.st_dev, info.st_ino, b"test-invoice-key".ljust(32, b"!"))

    def verify_invoice(self, db, formal, invoice, cents):
        original = formal.pdf(invoice["uid"])
        self.assertEqual(sha256(original).hexdigest(), invoice["sha256"])
        content = " ".join(page.extract_text() for page in PdfReader(BytesIO(original)).pages)
        self.assertIn(invoice["number"], content)
        self.assertIn(f"{cents / 100:,.2f}", content)
        row = db.execute(
            """SELECT i.status,i.gross_cents,i.gst_cents,l.gross_cents,l.student_id
                 FROM revenue_invoices i JOIN revenue_invoice_lines l ON l.invoice_id=i.id WHERE i.uid=?""",
            (invoice["uid"],),
        ).fetchone()
        self.assertEqual(tuple(row), ("issued", cents, 0, cents, self.sid))
        entries = db.execute(
            """SELECT account_code,debit_cents,credit_cents FROM revenue_ledger_entries
                WHERE source_uid=? AND event_type='invoiced' ORDER BY account_code""", (invoice["uid"],),
        ).fetchall()
        self.assertEqual({tuple(row) for row in entries},
                         {("CommissionReceivable", cents, 0), ("CommissionRevenue", 0, cents)})
        return original

    def test_deferral_reprices_draft_and_issues_new_amount_once(self):
        old_coe, draft_uid = self.seed()
        store = self.make_store()
        with self.db.transaction() as db:
            workflow = self.workflow(db)
            draft = workflow.invoice(draft_uid)
            formal = InstitutionInvoice(workflow, draft, rehearsal=True, payer_mail=False)
            old_token = formal.preview_token()
            before_pdf = formal.preview_pdf()
            context = accepted_offer_context(db, self.sid)
            self.assertIn("晚于已确认的首年学费年份", coe_first_year_reason(db, context, old_coe, {"year": 2026}))
        new_coe, path = self.defer(old_coe)
        with self.db.transaction() as db, patch("revenue.authority_formal.configured_invoice_store", return_value=store):
            workflow = self.workflow(db)
            terms = workflow.terms()
            stale = workflow.invoice(draft_uid)
            self.assertEqual(stale["gross_cents"], 180_000)
            self.assertTrue(workflow.draft_needs_repreview(stale, terms))
            formal = InstitutionInvoice(workflow, stale, rehearsal=True, payer_mail=False)
            with self.assertRaisesRegex(ValueError, "重新复核"):
                formal.issue(old_token)
            self.assertEqual(db.execute("SELECT count(*) FROM revenue_invoices").fetchone()[0], 0)
            service = RevenueService(workflow.repo)
            self.record_attendance(service, self.actual_date, "new")
            with self.assertRaisesRegex(ValueError, "重新预览"):
                workflow.repreview_invoice(draft_uid, terms["revision"], "deferral-basis-not-reviewed")
            evidence_id = self.record_tuition(db, new_coe, path, self.new_start, 2_400_000)
            component, = student_components(db, self.sid)
            self.assertEqual(component["deferred_start"], self.new_start)
            review_page = render_review(
                db, self.sid, {"grade": ["Year 10"], "contract": [workflow.uid]},
                "synthetic", "deferral-test-review", True, can_edit=True,
            )
            self.assertIn('name="fee_year" type="number" min="2000" max="2099" value="2026"', review_page)
            self.assertIn(f'name="effective_on" type="date" value="{self.new_start}"', review_page)
            sources = _source_rows(db, component, 2026, "Year 10", "year_1")
            self.assertTrue(any(item["current"] and item["document_id"] == evidence_id for item in sources["documents"]))
            form = {"component": self.component, "fee_year": "2026", "grade": "Year 10", "period": "year_1",
                    "effective_on": self.new_start, "contract": workflow.uid, "contract_revision": terms["revision"],
                    "review_reason": "SYNTHETIC deferral moved to 2026", "clause_reference": "SYNTHETIC Clause 1",
                    "basis": "coe", "source_document": str(evidence_id), "reviewed": "1", "previous_revision": "",
                    "source_revision": source_revision(component, sources), "idempotency_key": "deferral-review-accepted"}
            with self.assertRaisesRegex(ValueError, "课程开始日期"):
                save_review(db, self.sid, True, 1, {**form, "effective_on": self.actual_date})
            review = save_review(db, self.sid, True, 1, form)
            self.assertEqual(review["cents"], 2_400_000)
            self.assertEqual(review["effective_on"], self.new_start)
            amounts = db.execute(
                """SELECT t.status,t.tuition_cents FROM revenue_tuition_facts t
                     JOIN revenue_enrolment_components c ON c.id=t.enrolment_component_id
                    WHERE c.uid=? ORDER BY t.id""", (self.component,),
            ).fetchall()
            self.assertEqual([tuple(row) for row in amounts], [("superseded", 1_800_000), ("active", 2_400_000)])
            refreshed = workflow.repreview_invoice(draft_uid, terms["revision"], "deferral-new-preview")
            self.assertEqual(refreshed["uid"], draft_uid)
            self.assertEqual(refreshed["gross_cents"], 240_000)
            self.assertEqual(refreshed["lines"][0]["commission_start"], self.new_start)
            self.assertFalse(workflow.draft_needs_repreview(refreshed, terms))
            formal = InstitutionInvoice(workflow, refreshed, rehearsal=True, payer_mail=False)
            with self.assertRaisesRegex(ValueError, "重新预览"):
                formal.issue(old_token)
            token = formal.preview_token()
            invoice = formal.issue(token)
            self.assertEqual(formal.issue(token)["uid"], invoice["uid"])
            self.assertEqual(db.execute("SELECT count(*) FROM revenue_invoices").fetchone()[0], 1)
            self.assertEqual(db.execute(
                "SELECT count(*) FROM revenue_outbox_events WHERE event_type LIKE '%mail%queued%'"
            ).fetchone()[0], 0)
            filed_pdf = self.verify_invoice(db, formal, invoice, 240_000)
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
            self.assertEqual(db.execute("PRAGMA quick_check").fetchone()[0], "ok")
        self.save_report("repriced", {
            "old_coe_start": self.old_start, "new_coe_start": self.new_start, "confirmed_actual_attendance": self.actual_date,
            "previous_draft_cents": 180_000, "reviewed_tuition_cents": review["cents"], "commission_basis_points": 1000,
            "issued_cents": invoice["gross_cents"], "issued_invoice_number": invoice["number"],
            "issued_pdf_sha256": invoice["sha256"], "issued_invoice_count": 1, "outbound_invoice_mail_queued": 0,
            "original_draft_rejected": True, "stale_preview_token_rejected": True,
        }, {"old-draft.pdf": before_pdf, "issued-simulation.pdf": filed_pdf})

    def test_issued_invoice_is_immutable_and_flagged_for_review(self):
        notice = "CoE 已延期，请保留原财务记录并人工核对计佣期间及差额。"
        old_coe, draft_uid = self.seed()
        store = self.make_store()
        with self.db.transaction() as db, patch("revenue.authority_formal.configured_invoice_store", return_value=store):
            workflow = self.workflow(db)
            draft = workflow.invoice(draft_uid)
            formal = InstitutionInvoice(workflow, draft, rehearsal=True, payer_mail=False)
            invoice = formal.issue(formal.preview_token())
            before = self.verify_invoice(db, formal, invoice, 180_000)
            issue_date = formal.invoice_row(invoice["uid"])["issue_date"]
            def encrypted_proof(name):
                return stage_revenue_upload(
                    None, SimpleNamespace(filename=f"{name}.pdf", content_type="application/pdf",
                                          data=self.pdf(f"SYNTHETIC {name} evidence")),
                    {".pdf"}, encrypted_store=store,
                )

            formal.delivery(None, invoice["uid"], issue_date, encrypted_proof("delivery"), 15)
            payment = formal.record_payment(invoice["uid"], invoice["entity_id"], 180_000, issue_date,
                                            "SYNTHETIC-DEFERRED-OLD-INVOICE", encrypted_proof("remittance"))
            self.assertEqual(payment["outstanding_cents"], 0)
            reconciliation = formal.reconcile(None, invoice["uid"], True)
            self.assertEqual(reconciliation["status"], "confirmed")
            original_settlement = formal.detail(invoice["uid"])["settlement"]
            self.assertEqual(original_settlement["status"], "reconciled")
            page = render_workflow(
                workflow, "synthetic", "deferral-test-invoice",
                terms=workflow.terms(), invoice=workflow.invoice(draft_uid),
            )
            self.assertNotIn(notice, page)
        self.defer(old_coe)
        with self.db.transaction() as db, patch("revenue.authority_formal.configured_invoice_store", return_value=store):
            workflow = self.workflow(db)
            terms = workflow.terms()
            original = workflow.invoice(draft_uid)
            self.assertTrue(workflow.invoice_issued(draft_uid))
            self.assertFalse(workflow.draft_needs_repreview(original, terms))
            self.assertIn("人工核对", change_review(workflow, terms, original["lines"][0], 180_000)["reason"])
            formal = InstitutionInvoice(workflow, original, rehearsal=True, payer_mail=False)
            self.assertEqual(self.verify_invoice(db, formal, invoice, 180_000), before)
            self.assertEqual(formal.detail(invoice["uid"])["settlement"], original_settlement)
            self.assertTrue(workflow.invoice_deferral_review_required(original))
            page = render_workflow(
                workflow, "synthetic", "deferral-test-invoice", terms=terms, invoice=original,
            )
            self.assertIn(notice, page)
            self.assertEqual(db.execute("SELECT count(*) FROM revenue_payments").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT count(*) FROM revenue_invoices").fetchone()[0], 1)
        self.save_report("preserved", {
            "old_coe_start": self.old_start, "new_coe_start": self.new_start,
            "retained_invoice_number": invoice["number"], "retained_gross_cents": 180_000,
            "retained_pdf_sha256": invoice["sha256"], "manual_review_flag": True,
            "retained_received_cents": 180_000, "retained_outstanding_cents": 0,
            "retained_settlement_status": original_settlement["status"],
        }, {})

    def save_report(self, label, data, pdfs):
        parent = ACTIVE.root / "integration" / "coe-deferral-invoice"
        parent.mkdir(parents=True, exist_ok=True)
        output = parent / f"{label}-{uuid4().hex[:10]}"
        output.mkdir()
        for name, payload in pdfs.items():
            (output / name).write_bytes(payload)
        (output / "result.json").write_text(json.dumps({"simulation": True, **data}, indent=2) + "\n")
        print(f"Acceptance evidence: {output}")
