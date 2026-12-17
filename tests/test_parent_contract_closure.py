"""Parent links must follow the application, independently of the staff archive."""
from unittest.mock import patch

import app
from tests.test_parent_contract_completion import ParentCompletionFixture


class ParentClosureTests(ParentCompletionFixture):
    def setUp(self):
        super().setUp()
        with self.db.transaction() as conn:
            conn.execute("ALTER TABLE contracts ADD COLUMN application_cycle_id INTEGER")
            conn.execute("CREATE TABLE application_cycles(id,student_id,status,outcome,opened_at,closed_at)")
            conn.execute("""INSERT INTO application_cycles VALUES
                (1,'SIGNTEST','active',NULL,'2026-10-01',NULL)""")
            conn.execute("UPDATE contracts SET application_cycle_id=1 WHERE id=?", (self.cid,))
            conn.execute("ALTER TABLE visa_cases ADD COLUMN application_cycle_id INTEGER")
            conn.execute("""CREATE TABLE visa_case_confirmed_decisions(
                visa_case_id,decision_type,confirmed_by,confirmed_at)""")

    def close(self, outcome):
        self.db.execute("""UPDATE application_cycles SET status='closed',outcome=?,
                           closed_at='2026-11-01' WHERE id=1""", (outcome,))

    def test_all_public_endpoints_and_staff_archive(self):
        grant = app.issue_contract_download_grant(app.fernet(), self.link, self.final)
        for outcome in ('withdrawn','granted','refused'):
            self.close(outcome)
            for handle, args in [
                (self.h.contract_signing_portal, ('GET', self.token)),
                (self.h.contract_signing_login, ('GET', self.token)),
                (self.h.contract_signing_submit, ('POST', self.token)),
                (self.h.contract_signing_final_pdf, ('GET', self.token, 'view')),
                (self.h.contract_signing_final_pdf, ('GET', self.token, 'download')),
            ]:
                with self.subTest(outcome=outcome, route=handle.__name__, action=args[-1]):
                    self.output.clear()
                    handle(*args)
                    self.assertEqual(self.output['status'], 410)
                    self.assertIn('合同链接已失效', self.output['html'])
                    self.assertNotIn('Synthetic contract', self.output['html'])
                    self.assertEqual(self.h.wfile.getvalue(), b'')
            with self.assertRaisesRegex(ValueError, '本轮申请已结束'):
                self.h.contract_signing_create_link(self.cid, regenerate=True)
        self.h.headers = {}
        self.h.query = {'download_grant':[grant]}
        self.output.clear()
        self.h.contract_signing_final_pdf('GET', self.token, 'download')
        self.assertEqual(self.output['status'], 410)
        self.assertEqual(self.h.wfile.getvalue(), b'')
        self.h.user = {'id':1,'username':'admin','role':'Admin'}
        with patch.object(app, 'can_view_contract_center', return_value=True):
            self.h.contract_center_download('GET', self.cid, 'final')
        self.assertEqual(self.output['status'], 200)
        self.assertEqual(self.h.wfile.getvalue(), self.final.read_bytes())
        self.assertEqual(self.db.one('SELECT status FROM contract_signing_links WHERE id=?',(self.lid,))[0], 'signed')

    def test_legacy_interval_and_new_cycle(self):
        self.close('withdrawn')
        self.db.execute("UPDATE contracts SET application_cycle_id=NULL WHERE id=?", (self.cid,))
        self.db.execute("INSERT INTO application_cycles VALUES(2,'SIGNTEST','active',NULL,'2026-11-02',NULL)")
        self.assertTrue(app.parent_contract_link_closed(self.cid))
        self.db.execute("UPDATE contracts SET generated_at='2026-11-03' WHERE id=?", (self.cid,))
        self.assertFalse(app.parent_contract_link_closed(self.cid))
        self.db.execute("UPDATE contracts SET application_cycle_id=2 WHERE id=?", (self.cid,))
        self.assertFalse(app.parent_contract_link_closed(self.cid))

    def test_confirmation_covers_guardian_without_closing_student_workflow(self):
        self.db.execute("""INSERT INTO visa_cases(id,student_id,case_type,application_cycle_id,created_at,updated_at)
                           VALUES(88,'SIGNTEST','590 Guardian Visa',1,'2026-10-01','2026-10-01')""")
        self.assertFalse(app.parent_contract_link_closed(self.cid))
        self.db.execute("INSERT INTO visa_case_confirmed_decisions VALUES(88,'grant',1,'2026-10-31')")
        self.assertTrue(app.parent_contract_link_closed(self.cid))
        self.assertEqual(self.db.one("SELECT status FROM application_cycles WHERE id=1")[0], 'active')
        self.db.execute("UPDATE visa_case_confirmed_decisions SET decision_type='refusal'")
        self.assertTrue(app.parent_contract_link_closed(self.cid))
        self.db.execute("UPDATE visa_cases SET application_cycle_id=2 WHERE id=88")
        self.assertFalse(app.parent_contract_link_closed(self.cid))

    def test_pending_transfer_withdrawal_and_unsigned_link(self):
        self.db.execute("UPDATE contracts SET contract_type='TransferApplicationContract',application_cycle_id=NULL")
        self.close('granted')
        self.assertFalse(app.parent_contract_link_closed(self.cid))
        self.db.execute("""INSERT INTO audit_logs(action_type,contract_id,created_at,module_name)
                           VALUES('pending_transfer_withdrawn',?,'2026-10-31','contracts')""", (str(self.cid),))
        self.assertTrue(app.parent_contract_link_closed(self.cid))
        self.db.execute("UPDATE contract_signing_links SET status='active',signed_at=NULL")
        self.h.contract_signing_submit('POST', self.token)
        self.assertEqual(self.output['status'], 410)

    def test_auto_extraction_without_confirmation_does_not_block(self):
        self.db.execute("CREATE TABLE visa_result_status_current(visa_case_id,authority,effective_result)")
        self.db.execute("""INSERT INTO visa_cases(id,student_id,case_type,application_cycle_id,created_at,updated_at)
                           VALUES(89,'SIGNTEST','500 Student Visa',1,'2026-10-01','2026-10-01')""")
        self.db.execute("INSERT INTO visa_result_status_current VALUES(89,'auto','Granted')")
        self.assertFalse(app.parent_contract_link_closed(self.cid))
        self.h.contract_signing_final_pdf('GET',self.token,'download')
        self.assertEqual(self.output['status'], 200)
        self.assertEqual(self.h.wfile.getvalue(), self.final.read_bytes())
