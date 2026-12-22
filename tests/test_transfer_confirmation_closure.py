import unittest

from tests import test_business_change_school_chain as school_fixture


class TransferConfirmationClosureTests(unittest.TestCase):
    def test_local_first_admission_is_a_green_closure_without_international_documents(self):
        from student_lifecycle.enrolment import SchoolEnrolmentService
        from student_management_summary import load_student_management_summary_map

        fixture = school_fixture.SchoolMaterialChainTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        school_id = fixture.db.execute(
            """INSERT INTO schools(school_name,state,sector_key,school_type,created_at,updated_at)
               VALUES('Synthetic Local School','VIC','public','Secondary',?,?)""", (fixture.stamp, fixture.stamp),
        )
        fixture.db.execute("UPDATE students SET visa_status='澳洲公民' WHERE student_id=?", (fixture.sid,))
        service = SchoolEnrolmentService(fixture.db.path, clock=lambda: fixture.stamp)
        enrolment = service.confirm_local_admission(
            student_id=fixture.sid, school_id=school_id, school_name_snapshot="Synthetic Local School",
            actor_user_id=1, reason="Synthetic school admission", start_date="2035-01-31", school_confirmed=True,
        )
        self.assertEqual("upcoming", enrolment.role)
        with fixture.db.read_snapshot() as conn:
            summary = load_student_management_summary_map(conn, [fixture.sid])[fixture.sid]
        self.assertEqual(("admission_completed", "成功结案 · 入学成功"), (summary.stage_key, summary.stage_label))

    def test_uploaded_official_confirmation_can_close_without_offer_coe_or_payment(self):
        fixture = school_fixture.SchoolMaterialChainTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        db, handler, student_id, cycle_id = fixture.db, fixture.h, fixture.sid, fixture.cycle
        with db.transaction() as conn:
            conn.execute(
                """INSERT INTO parent_form_tokens(token,student_id,expires_at,submitted_at,created_by,created_at,intake_type)
                   VALUES('synthetic-transfer-intake',?,'2035-01-01',?,1,?,'new_student_transfer')""",
                (student_id, fixture.stamp, fixture.stamp),
            )
            conn.execute(
                "UPDATE application_cycles SET parent_form_token='synthetic-transfer-intake' WHERE id=?",
                (cycle_id,),
            )
            schools = [
                conn.execute(
                    """INSERT INTO schools(school_name,state,sector_key,school_type,created_at,updated_at)
                       VALUES(?,'VIC','public','Secondary',?,?)""", (name, fixture.stamp, fixture.stamp),
                ).lastrowid
                for name in ("Synthetic Old Public School", "Synthetic New Public School")
            ]
        ordinary = fixture.review("COE + OSHC", "LetterOfConfirmation")
        document = fixture.review("COE + OSHC", "ConfirmationOfTransfer")
        for original, expected in ((ordinary, "error"), (document, "success")):
            handler.form = {
                "action": "transfer_letter", "reviewed": "yes", "document_id": str(original["id"]),
                "former_school_id": str(schools[0]), "destination_school_id": str(schools[1]),
                "approval_date": "2026-07-30",
                "issued_date": "2026-08-01", "effective_date": "2035-01-31",
            }
            if expected == "success":
                handler.form["approval_date"] = "2035-01-01"
                self.assertEqual("error", handler.student_application_close("POST", student_id, cycle_id)[2])
                self.assertIsNone(db.one("SELECT id FROM transfer_confirmation_reviews"))
                handler.form["approval_date"] = "2026-07-30"
            self.assertEqual(expected, handler.student_application_close("POST", student_id, cycle_id)[2])
        handler.form = {
            "action": "close", "result": "transfer_completed", "visa_not_required": "yes",
            "reason": "Existing student visa and OSHC verified by staff.",
        }
        self.assertEqual("success", handler.student_application_close("POST", student_id, cycle_id)[2])
        self.assertEqual("transfer_completed", db.one(
            "SELECT result FROM application_cycle_closures WHERE application_cycle_id=?", (cycle_id,),
        )[0])
        dates = db.one(
            """SELECT approval_date, issued_date, effective_date FROM transfer_confirmation_reviews
               WHERE application_cycle_id=?""", (cycle_id,),
        )
        self.assertEqual(("2026-07-30", "2026-08-01", "2035-01-31"), tuple(dates))
        records = db.all("SELECT * FROM coe_oshc WHERE student_id=?", (student_id,))
        self.assertIn("30/07/2026", handler.coe_panel(student_id, records))
        self.assertEqual(0, db.one("SELECT count(*) FROM student_school_enrolments WHERE student_id=?", (student_id,))[0])
        self.assertEqual(0, db.one("SELECT count(*) FROM offers WHERE student_id=?", (student_id,))[0])
        self.assertEqual(0, db.one("SELECT count(*) FROM payments WHERE student_id=?", (student_id,))[0])
