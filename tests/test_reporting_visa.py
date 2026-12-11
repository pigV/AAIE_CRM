import sqlite3
import unittest
from unittest.mock import patch

from reporting_visa import load_visa_metrics


class ReportingVisaTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.addCleanup(self.conn.close)
        self.conn.executescript(
            """
            CREATE TABLE application_cycles(id INTEGER PRIMARY KEY, student_id TEXT,
                education_stream TEXT);
            CREATE TABLE visa_cases(id INTEGER PRIMARY KEY, student_id TEXT, application_cycle_id INTEGER,
                visa_subclass TEXT, case_type TEXT, result_status TEXT, archived_at TEXT,
                applicant_name TEXT);
            CREATE TABLE visa_decision_events(id INTEGER PRIMARY KEY, visa_case_id INTEGER,
                application_cycle_id INTEGER, student_id TEXT, decision_type TEXT,
                decision_date TEXT, confirmed_at TEXT, visa_record_id INTEGER);
            CREATE TABLE visa_case_confirmed_decisions(visa_case_id INTEGER PRIMARY KEY,
                decision_type TEXT, decision_date TEXT, confirmed_by INTEGER, confirmed_at TEXT);
            CREATE TABLE visa_result_status_current(visa_case_id INTEGER PRIMARY KEY,
                effective_result TEXT, manual_override INTEGER, conflict INTEGER);
            CREATE TABLE student_documents(id INTEGER PRIMARY KEY, student_id TEXT, document_type TEXT,
                file_path TEXT);
            CREATE TABLE visa_case_document_links(visa_case_id INTEGER, student_document_id INTEGER,
                document_role TEXT, status TEXT, used_in_this_case INTEGER);
            CREATE TABLE visa_checklist_items(id INTEGER PRIMARY KEY, visa_case_id INTEGER,
                item_key TEXT, document_type TEXT);
            CREATE TABLE coe_oshc(id INTEGER PRIMARY KEY, student_id TEXT, application_cycle_id INTEGER,
                document_kind TEXT, file_path TEXT, school_name TEXT, letter_year_level TEXT);
            CREATE TABLE transfer_coe_confirmations(coe_oshc_id INTEGER, document_id INTEGER);
            INSERT INTO application_cycles VALUES (11,'260001','school_education'),
                (21,'260002','school_education');
            INSERT INTO visa_cases VALUES
                (1,'260001',11,'500','Student Visa','Granted',NULL,NULL),
                (2,'260001',11,'590','Student Guardian Visa','Granted',NULL,'Parent A'),
                (3,'260001',11,'500','Student Visa','Granted',NULL,NULL),
                (4,'260001',11,'500','Student Visa','Refused',NULL,NULL),
                (5,'260002',21,'500','Student Visa','Granted',NULL,NULL),
                (6,'260001',21,'500','Student Visa','Granted',NULL,NULL),
                (7,'260001',11,'600','Visitor Visa','Granted',NULL,NULL),
                (8,'260001',11,'500','Student Visa','Granted','2026-11-01',NULL);
            INSERT INTO visa_decision_events VALUES
                (1,1,11,'260001','grant','2026-02-12','2026-03-01',NULL),
                (3,3,11,'260001','grant',NULL,'2026-02-10',NULL),
                (4,4,11,'260001','refusal','2026-02-17','2026-03-01',NULL),
                (5,5,21,'260002','grant','2026-01-02','2026-03-01',NULL),
                (6,6,21,'260001','grant','2026-01-02','2026-03-01',NULL),
                (7,7,11,'260001','grant','2026-06-15','2026-07-01',NULL),
                (8,8,11,'260001','grant','2026-05-09','2026-06-01',NULL);
            INSERT INTO visa_case_confirmed_decisions VALUES
                (2,'grant','2026-03-01',1,'2026-04-01');
            INSERT INTO coe_oshc VALUES
                (100,'260001',11,'COE','a.pdf','A School','Year 4'),
                (101,'260001',11,'COE','b.pdf','B School','Year 11'),
                (102,'260001',11,'OSHC','oshc.pdf','Not a School',NULL),
                (103,'260002',21,'COE','b.pdf','Different owner',NULL);
            INSERT INTO student_documents VALUES
                (200,'260001','COE','a.pdf'), (201,'260001','COE','b.pdf'),
                (202,'260001','OSHC','oshc.pdf'), (203,'260002','COE','other.pdf');
            INSERT INTO visa_checklist_items VALUES (10,1,'student_offer_coe_coe','COE');
            INSERT INTO visa_case_document_links VALUES
                (1,201,'material_item:10','Linked',1),
                (1,200,'material_item:10','Removed',1),
                (1,202,'material_item:10','Linked',1),
                (1,203,'material_item:10','Linked',1);
            """
        )
        self.students = {"260001": {"student_id": "260001",
                                    "applying_year_level": "Year 2"}}

    def rows(self):
        return {row["source_id"]: row for row in load_visa_metrics(self.conn, self.students)}

    def test_application_coe_school_is_the_exact_case_link_and_ignores_other_students(self):
        row = self.rows()["1"]
        self.assertEqual(("grant", "2026-02-12", "B School", "b school"), tuple(
            row[key] for key in ("metric", "date", "school", "school_key")
        ))
        self.assertIn("secondary", row["stages"])
        self.assertEqual("/students/260001/visa-cases/1?visa_tab=visa_result", row["href"])

    def test_unlinked_coe_never_inherits_school_from_same_cycle(self):
        row = self.rows()["8"]
        self.assertEqual("2026-05-09", row["date"])
        self.assertTrue(row["countable"])
        self.assertEqual("", row["school_key"])
        self.assertIn("CoE", row["issue"])

    def test_later_coe_withdrawal_preserves_school_but_erroneous_material_does_not(self):
        self.conn.executescript("""
            ALTER TABLE student_documents ADD COLUMN document_status TEXT;
            ALTER TABLE student_documents ADD COLUMN voided_at TEXT;
            ALTER TABLE student_documents ADD COLUMN void_reason TEXT;
            UPDATE student_documents SET
                document_status='voided', voided_at='2026-08-01',
                void_reason='[source-material-withdrawal] Later withdrawal'
            WHERE id=201;
        """)
        self.assertEqual("B School", self.rows()["1"]["school"])
        self.conn.execute("UPDATE student_documents SET void_reason=? WHERE id=201",
                          ("[school-material-correction] Wrong original attachment",))
        self.assertEqual("", self.rows()["1"]["school"])

    def test_automatic_checklist_match_is_not_evidence_of_visa_school(self):
        self.conn.execute("ALTER TABLE visa_case_document_links ADD COLUMN source TEXT")
        self.conn.execute("UPDATE visa_case_document_links SET source='Application File Center'")
        row = self.rows()["1"]
        self.assertTrue(row["countable"])
        self.assertEqual("", row["school"])
        self.assertIn("CoE", row["issue"])

    def test_ambiguous_exact_links_are_reviewable_without_emptying_grant_total(self):
        self.conn.execute("UPDATE visa_case_document_links SET status='Linked' WHERE student_document_id=200")
        row = self.rows()["1"]
        self.assertTrue(row["countable"])
        self.assertEqual("", row["school_key"])
        self.assertIn("CoE", row["issue"])

    def test_decision_date_never_falls_back_to_confirmed_at_and_590_is_separate(self):
        rows = self.rows()
        self.assertEqual(("guardian", "2026-03-01", "Parent A"), tuple(
            rows["2"][key] for key in ("metric", "date", "label")
        ))
        self.assertEqual(("refusal", "2026-02-17"), tuple(
            rows["4"][key] for key in ("metric", "date")
        ))
        self.assertFalse(rows["3"]["countable"])
        self.assertEqual("", rows["3"]["date"])
        self.assertNotIn("5", rows)
        self.assertNotIn("7", rows)
        self.assertFalse(rows["6"]["countable"])

    def test_explicit_result_conflict_prevents_counting_retained_grant(self):
        self.conn.execute("INSERT INTO visa_result_status_current VALUES (1,'Refused',1,1)")
        row = self.rows()["1"]
        self.assertFalse(row["countable"])
        self.assertIn("冲突", row["issue"])

    def test_transfer_cycle_grade_is_usable_without_inventing_a_coe_school(self):
        self.conn.executescript("""
            ALTER TABLE application_cycles ADD COLUMN source_student_case_id INTEGER;
            CREATE TABLE student_cases(id INTEGER PRIMARY KEY, student_id TEXT, case_type TEXT);
            CREATE TABLE transfer_cases(case_id INTEGER PRIMARY KEY, application_year_level TEXT);
            UPDATE application_cycles SET source_student_case_id=90 WHERE id=11;
            INSERT INTO student_cases VALUES (90,'260001','transfer');
            INSERT INTO transfer_cases VALUES (90,'Year 10');
        """)
        row = self.rows()["8"]
        self.assertIn("secondary", row["stages"])
        self.assertEqual("", row["school"])
        self.conn.execute("UPDATE student_cases SET student_id='260002' WHERE id=90")
        self.assertNotIn("secondary", self.rows()["8"]["stages"])

    def test_unified_case_authority_marks_an_unverifiable_grant_pending(self):
        self.conn.executescript("""
            CREATE TABLE visa_case_documents(id INTEGER PRIMARY KEY);
            CREATE TABLE visa_letter_extractions(id INTEGER PRIMARY KEY);
            CREATE TABLE visa_document_audit(id INTEGER PRIMARY KEY);
        """)
        with patch("reporting_visa.case_projection", return_value={
            "result_status": "Pending", "grant_date": "",
        }), patch("business_changes.runtime.enabled", return_value=True):
            rows = self.rows()
        self.assertFalse(rows["1"]["countable"])
        self.assertTrue(rows["8"]["countable"])

    def test_machine_proposal_is_neither_official_result_nor_date(self):
        self.conn.executescript("""
            CREATE TABLE visa_case_documents(id INTEGER PRIMARY KEY);
            CREATE TABLE visa_letter_extractions(id INTEGER PRIMARY KEY);
            CREATE TABLE visa_document_audit(id INTEGER PRIMARY KEY);
        """)
        def projection(_connection, _case_id, *, read_text):
            self.assertEqual("", read_text({"file_path": "/never-access-this.pdf"}))
            return {"result_status": "Granted", "grant_date": "2026-01-31"}

        with patch("reporting_visa.case_projection", side_effect=projection):
            rows = self.rows()
        self.assertEqual("2026-02-12", rows["1"]["date"])
        self.assertFalse(rows["3"]["countable"])

    def test_only_staff_audited_grant_date_correction_can_override_formal_date(self):
        self.conn.executescript("""
            CREATE TABLE users(id INTEGER PRIMARY KEY);
            INSERT INTO users VALUES (1);
            CREATE TABLE visa_document_audit(id INTEGER PRIMARY KEY, visa_case_id INTEGER,
                action TEXT, after_json TEXT, actor_user_id INTEGER, occurred_at TEXT, document_id INTEGER);
            INSERT INTO visa_document_audit VALUES
                (1,1,'grant_date_corrected','{"value":"2026-01-31"}',1,'2026-03-10',NULL),
                (2,8,'grant_date_corrected','{"value":"2026-06-01"}',99,'2026-06-02',NULL);
        """)
        rows = self.rows()
        self.assertEqual("2026-01-31", rows["1"]["date"])
        self.assertEqual("2026-05-09", rows["8"]["date"])
        self.conn.execute("UPDATE visa_document_audit SET after_json=? WHERE id=1", ('{"value":""}',))
        self.assertEqual("2026-02-12", self.rows()["1"]["date"])

    def test_legacy_visa_classes_require_explicit_student_identity(self):
        self.conn.execute("UPDATE visa_cases SET visa_subclass=NULL,case_type='Visitor Visa' WHERE id=7")
        self.conn.execute("UPDATE visa_cases SET visa_subclass=NULL,case_type='Unknown' WHERE id=3")
        self.conn.execute("UPDATE visa_cases SET visa_subclass=NULL WHERE id=1")
        rows = self.rows()
        self.assertNotIn("7", rows)
        self.assertNotIn("3", rows)
        self.assertEqual("2026-02-12", rows["1"]["date"])

    def test_read_only_connection_can_render_an_archived_historical_grant(self):
        self.conn.commit()
        self.conn.execute("PRAGMA query_only=ON")
        self.assertEqual("2026-05-09", self.rows()["8"]["date"])
        self.assertTrue(self.rows()["8"]["countable"])
        self.assertEqual("/students/260001?tab=visa&application_cycle_id=11", self.rows()["8"]["href"])


if __name__ == "__main__":
    unittest.main()
