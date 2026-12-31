import json
from pathlib import Path
import sqlite3
import unittest

from cycle_closure import (
    ApplicationBusinessTypeConflict, active_cycle_for_closure, closure_business_type,
    confirm_visa_scope, local_admission_block_reason, reconcile_visa_cycle,
)
from tests import test_visa_documents_candidate as visa_fixture


class FirstRoundBusinessTypeTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.addCleanup(self.conn.close)
        self.conn.executescript("""
            CREATE TABLE students(student_id, source_token, form_data_json);
            CREATE TABLE parent_form_tokens(token,student_id,intake_type);
            CREATE TABLE application_cycles(id,student_id,cycle_type,sequence_no,status,
                parent_form_token,source_student_case_id);
            INSERT INTO students VALUES ('SYNTHETIC','manual','{"manual_application_intent":"transfer"}');
            INSERT INTO application_cycles VALUES (1,'SYNTHETIC','initial',1,'active',NULL,NULL);
        """)

    def business_type(self, cycle_id=1):
        return closure_business_type(active_cycle_for_closure(self.conn, cycle_id, "SYNTHETIC"))

    def test_first_manual_round_resolves_transfer_or_progression(self):
        self.assertEqual("transfer", self.business_type())
        self.conn.execute("UPDATE students SET form_data_json=?", ('{"manual_application_intent":"progression"}',))
        self.assertEqual("progression", self.business_type())

    def test_closed_round_and_unrelated_next_round_do_not_take_manual_intent(self):
        self.conn.execute("UPDATE application_cycles SET status='closed' WHERE id=1")
        self.conn.execute("INSERT INTO application_cycles VALUES (2,'SYNTHETIC','initial',2,'active',NULL,NULL)")
        with self.assertRaisesRegex(ValueError, "当前申请轮次已结束"):
            self.business_type()
        self.assertEqual("initial", self.business_type(2))
        self.conn.execute("UPDATE application_cycles SET cycle_type='progression',source_student_case_id=3 WHERE id=2")
        self.assertEqual("progression", self.business_type(2))

    def test_conflicting_parent_and_manual_intent_requires_review(self):
        self.conn.execute("INSERT INTO parent_form_tokens VALUES ('synthetic','SYNTHETIC','new_student_progression')")
        self.conn.execute("UPDATE application_cycles SET parent_form_token='synthetic'")
        with self.assertRaises(ApplicationBusinessTypeConflict):
            self.business_type()
        self.conn.execute("UPDATE application_cycles SET sequence_no=2")
        self.assertEqual("progression", self.business_type())
        self.conn.execute("UPDATE parent_form_tokens SET student_id='OTHER'")
        with self.assertRaisesRegex(ApplicationBusinessTypeConflict, '家长表单归属'):
            self.business_type()


class LocalAdmissionEligibilityTests(unittest.TestCase):
    def test_only_confirmed_local_identity_is_eligible(self):
        for identity in ("澳洲PR", "澳洲公民"):
            with self.subTest(identity=identity):
                self.assertIsNone(local_admission_block_reason(identity, (), None))
        for identity in (None, "中国护照", "其他", "不确定"):
            with self.subTest(identity=identity):
                self.assertIn("未确认本地生身份", local_admission_block_reason(identity, (), None))

    def test_pending_case_is_blocked_without_a_current_exclusion(self):
        cases = [{"id": 30, "archived_at": None, "result_status": "Pending"}]
        for review in (None, ((30,), (30,)), ((), (20, 30))):
            with self.subTest(review=review):
                self.assertIn("签证案件", local_admission_block_reason("澳洲PR", cases, review))
        self.assertIsNone(local_admission_block_reason("澳洲PR", cases, ((), (30,))))

    def test_archived_case_does_not_block_local_admission(self):
        cases = [{"id": 30, "archived_at": "2026-12-01", "result_status": "Pending"}]
        self.assertIsNone(local_admission_block_reason("澳洲公民", cases, None))


class VisaClosureScopeTests(unittest.TestCase):
    def setUp(self):
        self.fixture = visa_fixture.VisaDocumentsCandidateTests()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.conn = self.fixture.conn
        self.fixture.student_cycle()
        self.conn.execute("ALTER TABLE visa_cases ADD COLUMN visa_type TEXT")
        self.conn.execute("UPDATE visa_cases SET visa_type='500 Student Visa' WHERE id=1")
        self.conn.execute(
            "UPDATE visa_cases SET visa_type='590 Guardian Visa',student_id='S1',application_cycle_id=1 WHERE id=2"
        )
        self.conn.executescript((Path(__file__).parents[1] / "migrations/20261221_074_application_cycle_closure.sql").read_text())

    def confirm_grant(self, case_id):
        extraction = self.fixture.extract(case_id)
        self.fixture.service.confirm_letter(
            self.conn, case_id, extraction["id"], values=json.loads(extraction["proposed_json"]),
            **self.fixture.actor,
        )

    def closure(self):
        cycle = self.conn.execute("SELECT status,outcome FROM application_cycles WHERE id=1").fetchone()
        result = self.conn.execute("SELECT result FROM application_cycle_closures WHERE application_cycle_id=1").fetchone()
        return (*cycle, result[0] if result else None)

    def set_scope(self, *cases):
        confirm_visa_scope(self.conn, 1, "S1", cases, 1, visa_fixture.STAMP)

    def test_student_grant_waits_for_guardian_and_exact_confirmed_letter(self):
        self.set_scope(1, 2)
        self.confirm_grant(1)
        self.assertEqual(("active", None, None), self.closure())
        self.fixture.extract(2)
        self.assertEqual(("active", None, None), self.closure())
        second = self.conn.execute("SELECT * FROM visa_letter_extractions WHERE visa_case_id=2").fetchone()
        self.fixture.service.confirm_letter(
            self.conn, 2, second["id"], values=json.loads(second["proposed_json"]), **self.fixture.actor,
        )
        self.assertEqual(("closed", "granted", "visa_granted"), self.closure())
        self.assertFalse(reconcile_visa_cycle(self.conn, 1, 1, visa_fixture.STAMP))

    def test_guardian_grant_before_student_keeps_cycle_active(self):
        self.set_scope(1, 2)
        self.confirm_grant(2)
        self.assertEqual(("active", None, None), self.closure())
        self.confirm_grant(1)
        self.assertEqual(("closed", "granted", "visa_granted"), self.closure())

    def test_excluded_guardian_is_not_required_for_student_only_service(self):
        self.set_scope(1)
        self.confirm_grant(1)
        self.assertEqual(("closed", "granted", "visa_granted"), self.closure())

    def test_student_only_cycle_closes_without_an_extra_scope_confirmation(self):
        self.conn.execute("UPDATE visa_cases SET application_cycle_id=NULL WHERE id=2")
        self.confirm_grant(1)
        self.assertEqual(("closed", "granted", "visa_granted"), self.closure())

    def test_newly_added_case_invalidates_an_old_scope_review(self):
        self.conn.execute("UPDATE visa_cases SET application_cycle_id=NULL WHERE id=2")
        self.set_scope(1)
        self.conn.execute("UPDATE visa_cases SET application_cycle_id=1 WHERE id=2")
        self.confirm_grant(1)
        self.assertEqual(("active", None, None), self.closure())

    def test_partial_refusal_does_not_create_a_round_closure(self):
        self.set_scope(1, 2)
        self.confirm_grant(1)
        refusal = self.fixture.extract(2, text="IMMI Visa Refusal Notification\nDate of refusal: 5 September 2026")
        self.fixture.service.confirm_letter(
            self.conn, 2, refusal["id"], values=json.loads(refusal["proposed_json"]), **self.fixture.actor,
        )
        self.assertEqual(("active", None, None), self.closure())


class ClosureArchiveTests(unittest.TestCase):
    def test_archive_reads_original_notes_and_one_legacy_note_per_closed_round(self):
        from cycle_closure import archive_result_label, closure_archive

        connection = sqlite3.connect(":memory:")
        self.addCleanup(connection.close)
        connection.executescript("""
            CREATE TABLE application_cycles(id,student_id,sequence_no,cycle_type,status,outcome,closed_at);
            CREATE TABLE application_cycle_closures(application_cycle_id,result,source,note,actor_user_id,closed_at);
            CREATE TABLE users(id,display_name,username);
            CREATE TABLE audit_logs(id,student_id,record_id,module_name,action_type,status,new_value,created_at,username);
            INSERT INTO application_cycles VALUES
                (1,'S',1,'initial','closed','withdrawn','2026-01-27'),
                (2,'S',2,'progression','closed','withdrawn','2026-02-26'),
                (3,'S',3,'transfer','closed','granted','2026-04-04'),
                (4,'S',4,'initial','closed','superseded_by_transfer','2026-06-06'),
                (5,'S',5,'transfer','active',NULL,NULL),
                (6,'OTHER',1,'initial','closed','withdrawn','2026-01-21');
            INSERT INTO application_cycle_closures VALUES
                (2,'family_abandoned','staff','Recorded closure note',9,'2026-02-26'),
                (6,'family_abandoned','staff','Other student',9,'2026-01-21');
            INSERT INTO users VALUES (9,'Original Staff','original_staff');
            INSERT INTO audit_logs VALUES
                (1,'S','1','application_cycles','application_withdrawn','success','{"reason":"Old note"}','2026-01-25','staff'),
                (2,'S','1','application_cycles','application_withdrawn','success','{"reason":"Final legacy note"}','2026-01-27','staff'),
                (3,'S','2','application_cycles','application_withdrawn','success','{"reason":"Duplicate"}','2026-02-26','staff'),
                (4,'OTHER','1','application_cycles','application_withdrawn','success','{"reason":"Other"}','2026-02-01','other');
        """)
        before = connection.total_changes
        records = closure_archive(connection, "S")
        self.assertEqual([3, 2, 1], [row["sequence_no"] for row in records])
        self.assertEqual([None, "Recorded closure note", "Final legacy note"], [row["note"] for row in records])
        self.assertEqual("Original Staff", records[1]["operator"])
        self.assertEqual("成功结案 · 已下签", archive_result_label(records[0]))
        self.assertEqual(before, connection.total_changes)
