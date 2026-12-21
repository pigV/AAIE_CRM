import json
from pathlib import Path
import unittest

from cycle_closure import confirm_visa_scope, reconcile_visa_cycle
from tests import test_visa_documents_candidate as visa_fixture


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
