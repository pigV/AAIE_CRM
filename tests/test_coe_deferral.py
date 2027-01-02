"""Exercise a selected CoE/CAAW version through the normal review handler."""
from hashlib import sha256
import unittest
from unittest.mock import patch

import app
from coe_deferral import commission_start, replacements, visa_versions
from current_coe_evidence import read_course_evidence
from revenue.commission_tuition import _review_date, source_revision
from visa_document_lifecycle import active_documents
from visa_documents_candidate import mark_submitted, register_document
from tests import test_business_change_school_chain as fixture


class CoeDeferralTests(unittest.TestCase):
    setUp = fixture.SchoolMaterialChainTests.setUp
    pdf = staticmethod(fixture.SchoolMaterialChainTests.pdf)

    def source(self, kind, course="Certificate IV"):
        path = self.student_root / (kind + course + ".pdf")
        path.write_bytes(self.pdf("ORIGINAL " + kind + " " + course))
        self.db.execute(
            """INSERT INTO student_documents(student_id,folder_category,document_type,original_name,
                            stored_name,file_path,uploaded_at,file_size)
                VALUES(?,'COE + OSHC',?,?,?,?,?,?)""",
            (self.sid, kind, path.name, path.name, str(path), self.stamp, path.stat().st_size),
        )
        record = self.db.execute(
            """INSERT INTO coe_oshc(student_id,application_cycle_id,document_kind,file_path,school_name,
                            coe_provider,coe_course,coe_start_date,coe_end_date,caaw_welfare_start_date,
                            caaw_welfare_end_date,created_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
            (self.sid, self.cycle, kind, str(path), self.school, self.school, course,
             "2027-01-15", "2029-07-30", "2027-01-01", "2029-08-01", self.stamp),
        )
        return record, path

    def upload(self, source_id, role, kind):
        self.h.form = {"deferral_kind": kind}
        self.h.files = [app.Upload("file", f"Reissued-{kind}.pdf", "application/pdf",
                                   self.pdf("REISSUED " + kind))]
        response = self.h.coe_deferral_upload("POST", self.sid, source_id, role.lower())
        self.assertEqual(response[0], "redirect", response)
        return response[1].split("/")[-1]

    def confirm(self, token, course="Certificate IV", start="2027-07-15"):
        self.h.form = {
            "checked_source": "1", "coe_provider": self.school, "coe_course": course,
            "coe_start_date": start, "coe_end_date": "2029-07-30",
            "caaw_welfare_start_date": "2027-07-01", "caaw_welfare_end_date": "2029-08-01",
        }
        return self.h.upload_review_confirm("POST", self.sid, token)

    def visa_case(self, cycle):
        return self.db.execute(
            "INSERT INTO visa_cases(student_id,application_cycle_id,created_at,updated_at,visa_case_name) VALUES(?,?,?,?,'SYNTHETIC')",
            (self.sid, cycle, self.stamp, self.stamp),
        )

    def test_coe_only_then_caaw_from_combined_original(self):
        source, original = self.source("COE_CAAW")
        other, unrelated = self.source("COE", "Diploma of Science")
        case = self.visa_case(self.cycle)
        other_case = self.visa_case(None)
        for target in (case, other_case):
            self.db.execute(
                """INSERT INTO visa_checklist_items(visa_case_id,item_name,title,category,document_type,created_at,updated_at)
                   VALUES(?,'COE','COE','Offer / COE','COE',?,?)""", (target, self.stamp, self.stamp),
            )
        original_document = self.db.one("SELECT id FROM student_documents WHERE file_path=?", (str(original),))[0]
        with self.db.transaction() as connection:
            visa_document = register_document(connection, case, file_path=str(original), original_name=original.name,
                                              version=1, sha256=sha256(original.read_bytes()).hexdigest(),
                                              actor_user_id=1, occurred_at=self.stamp, student_document_id=original_document)
            mark_submitted(connection, case, visa_document["id"], actor_user_id=1, occurred_at=self.stamp)
        token = self.upload(source, "COE", "COE")
        with self.db.read_snapshot() as connection:
            self.assertEqual(replacements(connection, self.sid), {})
        self.assertEqual(self.confirm(token)[2], "success")
        self.assertEqual(self.confirm(token)[2], "success")
        with self.db.read_snapshot() as connection:
            links = replacements(connection, self.sid)
            new = links[(source, "COE")]
            self.assertNotIn((source, "CAAW"), links)
            self.assertEqual(read_course_evidence(connection, student_id=self.sid).current, {other, new})
            self.assertEqual(commission_start(connection, new), "2027-07-15")
            version = visa_versions(connection, self.sid, self.cycle)[str(original)]
            self.assertEqual(version["current"], {"CAAW"})
        new_coe = self.db.one("SELECT file_path FROM coe_oshc WHERE id=?", (new,))["file_path"]
        cases = self.db.all("""SELECT l.visa_case_id FROM visa_case_document_links l
                              JOIN student_documents d ON d.id=l.student_document_id WHERE d.file_path=?""", (new_coe,))
        self.assertEqual([row[0] for row in cases], [case])
        with patch.object(self.h, "student_detail_row", return_value={"student_id": self.sid}):
            paths = lambda cid, name: {row["file_path"] for row in self.h.get_visa_required_files_for_material(
                self.sid, cid, {"material_name": name})}
            self.assertEqual(paths(case, "COE"), {new_coe, str(unrelated)})
            self.assertEqual(paths(case, "CAAW / Welfare / Accommodation"), {str(original)})
            self.assertNotIn(new_coe, paths(other_case, "COE"))
        self.assertEqual(self.confirm(self.upload(source, "CAAW", "CAAW"))[2], "success")
        with self.db.read_snapshot() as connection:
            self.assertEqual(visa_versions(connection, self.sid, self.cycle)[str(original)]["current"], set())
            self.assertNotIn(str(original), {document["file_path"] for document in active_documents(connection, case)})
            lodged = connection.execute("SELECT status,file_path FROM visa_immi_submissions WHERE visa_case_id=?", (case,)).fetchone()
            self.assertEqual(tuple(lodged), ("submitted", str(original)))
        self.assertTrue(original.is_file())
        self.assertTrue(unrelated.is_file())

    def test_combined_revision_changes_both_parts(self):
        source, original = self.source("COE_CAAW")
        self.assertEqual(self.confirm(self.upload(source, "CAAW", "COE_CAAW"))[2], "success")
        with self.db.read_snapshot() as connection:
            links = replacements(connection, self.sid)
            self.assertEqual(links[(source, "CAAW")], links[(source, "COE")])
            self.assertEqual(visa_versions(connection, self.sid, self.cycle)[str(original)]["history"], {"COE", "CAAW"})

    def test_review_page_shows_original_dates_and_both_replacement_choices(self):
        source, _ = self.source("COE_CAAW")
        self.h.message = lambda: ("", "")
        self.h.send_html = lambda markup: markup
        with patch.object(app.nas, "status", return_value={} , create=True):
            choose = self.h.coe_deferral_upload("GET", self.sid, source, "caaw")
            self.assertIn("仅更新 CAAW", choose)
            self.assertIn("同时更新 CoE 和 CAAW", choose)
            token = self.upload(source, "CAAW", "CAAW")
            review = self.h.upload_review("GET", self.sid, token)
        self.assertIn("01/01/2027", review)
        self.assertIn("caaw_welfare_start_date", review)
        self.assertNotIn('name="coe_start_date"', review)
        self.assertIn("确认新版并同步签证", review)

    def test_competing_confirmation_and_invalid_dates_keep_original_history(self):
        source, original = self.source("COE")
        first = self.upload(source, "COE", "COE")
        second = self.upload(source, "COE", "COE")
        self.confirm(first, start="2030-01-01")
        with self.db.read_snapshot() as connection:
            self.assertEqual(replacements(connection, self.sid), {})
        self.assertEqual(self.confirm(second)[2], "success")
        self.assertEqual(self.confirm(first)[0], 409)
        self.assertTrue(original.is_file())

    def test_commission_review_uses_new_start_and_invalidates_old_revision(self):
        record = dict(uid="course", school_id=1, course_id=2, acceptance_id=3, application_cycle_id=4,
                      actual_commencement_date="2027-07-22", coe_oshc_id=6)
        deferred = dict(record, deferred_start="2027-07-15")
        self.assertNotEqual(source_revision(record, {}), source_revision(deferred, {}))
        self.assertEqual(_review_date(deferred, 2027, "year_1", "2027-07-15"), "2027-07-15")
        with self.assertRaises(ValueError):
            _review_date(deferred, 2027, "year_1", "2027-01-15")

    def test_old_draft_requires_review_and_issued_invoice_is_preserved(self):
        from revenue.commission_receivables import change_review
        from revenue.institution_commission_draft import InstitutionCommissionDraft

        workflow = object.__new__(InstitutionCommissionDraft)
        workflow.target = ("school", None)
        workflow._deferral_start = lambda component: "2027-07-15"
        workflow.candidates = lambda terms, **kwargs: [{"uid": "course:year_1", "revision": "new"}]
        workflow.invoice_issued = lambda uid: uid == "issued"
        original = {"uid": "course:year_1", "component_uid": "course", "revision": "old"}
        terms = {"revision": "contract"}
        draft = {"uid": "draft", "terms_revision": "contract", "lines": [original]}
        issued = {**draft, "uid": "issued"}
        self.assertTrue(workflow.draft_needs_repreview(draft, terms))
        self.assertFalse(workflow.draft_needs_repreview(issued, terms))
        self.assertIn("人工核对", change_review(workflow, terms, original, 100)["reason"])
        self.assertFalse(workflow.invoice_deferral_review_required(draft))
        self.assertTrue(workflow.invoice_deferral_review_required(issued))
        current = {**original, "commission_start": "2027-07-15"}
        self.assertFalse(workflow.invoice_deferral_review_required({**issued, "lines": [current]}))
        self.assertEqual(original["revision"], "old")
