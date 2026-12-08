"""Archive only unsubmitted cases; retain immutable evidence and receivables."""
import importlib
import json
import sqlite3
import unittest
from html import escape
from unittest.mock import patch


STAMP = '2026-12-08T16:00:00+11:00'


class VisaCaseArchiveTests(unittest.TestCase):
    def setUp(self):
        self.c = sqlite3.connect(':memory:')
        self.c.row_factory = sqlite3.Row
        self.addCleanup(self.c.close)
        self.c.executescript('''
          CREATE TABLE users(id INTEGER PRIMARY KEY);
          INSERT INTO users VALUES(1);
          CREATE TABLE application_cycles(id INTEGER PRIMARY KEY,student_id TEXT);
          INSERT INTO application_cycles VALUES(7,'S1');
          CREATE TABLE visa_cases(id INTEGER PRIMARY KEY, student_id TEXT,applicant_id INTEGER,
            application_cycle_id INTEGER,visa_type TEXT,status TEXT,result_status TEXT,
            decision_status TEXT,actual_lodgement_date TEXT,lodgement_recorded_at TEXT,
            grant_date TEXT,refusal_date TEXT,archived_at TEXT,updated_at TEXT);
          INSERT INTO visa_cases(id,student_id,application_cycle_id,visa_type,status,result_status,decision_status)
            VALUES(1,'S1',7,'500 Student Visa','Draft','Pending','Pending');
          INSERT INTO visa_cases(id,applicant_id,visa_type,status,result_status,decision_status)
            VALUES(2,12,'590 Guardian Visa','Information Collection','Pending','Pending');
          CREATE TABLE visa_document_audit(id INTEGER PRIMARY KEY,visa_case_id INTEGER,
            document_id INTEGER,action TEXT,before_json TEXT,after_json TEXT,
            actor_user_id INTEGER,occurred_at TEXT);
          CREATE TABLE visa_case_documents(id INTEGER PRIMARY KEY,visa_case_id INTEGER,
            file_path TEXT,archived_at TEXT);
          INSERT INTO visa_case_documents VALUES(9,1,'/retained/original.pdf',NULL);
          CREATE TABLE revenue_fee_items(id INTEGER PRIMARY KEY,net_cents INTEGER,status TEXT);
          INSERT INTO revenue_fee_items VALUES(4,90000,'unbilled');
        ''')

    def archive(self, case_id=1, **changes):
        options = dict(actor_user_id=1, occurred_at=STAMP, reason='误建，不需要申请签证',
                       authorize=lambda conn, case: None)
        options.update(changes)
        return importlib.import_module('visa_case_lifecycle').archive_case(self.c, case_id, **options)

    def test_soft_delete_only_archives_case_and_audits_reason(self):
        before_docs = [tuple(r) for r in self.c.execute('SELECT * FROM visa_case_documents')]
        before_fees = [tuple(r) for r in self.c.execute('SELECT * FROM revenue_fee_items')]
        result = self.archive()
        self.assertEqual(STAMP, result['archived_at'])
        self.assertEqual(STAMP, self.c.execute('SELECT archived_at FROM visa_cases WHERE id=1').fetchone()[0])
        audit = self.c.execute('SELECT * FROM visa_document_audit').fetchone()
        self.assertEqual(('case_archived', 1, 1), (audit['action'], audit['actor_user_id'], audit['visa_case_id']))
        self.assertEqual('误建，不需要申请签证', json.loads(audit['after_json'])['reason'])
        self.assertEqual(before_docs, [tuple(r) for r in self.c.execute('SELECT * FROM visa_case_documents')])
        self.assertEqual(before_fees, [tuple(r) for r in self.c.execute('SELECT * FROM revenue_fee_items')])

    def test_independent_case_and_idempotent_retry_keep_first_audit(self):
        first = self.archive(2)
        second = self.archive(2, occurred_at='2026-12-09T16:00:00+11:00')
        self.assertEqual(first, second)
        self.assertEqual(1, self.c.execute('SELECT count(*) FROM visa_document_audit').fetchone()[0])

    def test_authorization_runs_before_write_and_before_archived_retry(self):
        def denied(conn, case):
            raise PermissionError('forbidden')
        with self.assertRaises(PermissionError):
            self.archive(authorize=denied)
        self.assertIsNone(self.c.execute('SELECT archived_at FROM visa_cases WHERE id=1').fetchone()[0])
        self.archive()
        with self.assertRaises(PermissionError):
            self.archive(authorize=denied)

    def test_actor_reason_and_time_are_required(self):
        for change in ({'actor_user_id':2}, {'actor_user_id':True}, {'reason':''},
                       {'reason':' '}, {'occurred_at':'invalid'}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.archive(**change)
        self.assertEqual(0, self.c.execute('SELECT count(*) FROM visa_document_audit').fetchone()[0])

    def test_lodged_or_decided_case_cannot_be_deleted(self):
        for field, value in [('status','Lodged'), ('status','S56 Requested'),
                             ('status','Granted'), ('result_status','Refused'),
                             ('decision_status','Granted'), ('actual_lodgement_date','2026-12-01'),
                             ('lodgement_recorded_at',STAMP), ('grant_date','2026-12-01')]:
            with self.subTest(field=field,value=value):
                old = self.c.execute(f'SELECT {field} FROM visa_cases WHERE id=1').fetchone()[0]
                self.c.execute(f'UPDATE visa_cases SET {field}=? WHERE id=1', (value,))
                with self.assertRaisesRegex(ValueError, '递交|结果|删除'):
                    self.archive()
                self.c.execute(f'UPDATE visa_cases SET {field}=? WHERE id=1', (old,))

    def test_retained_authority_blocks_even_when_case_projection_is_draft(self):
        self.c.execute('CREATE TABLE visa_case_confirmed_decisions(visa_case_id INTEGER)')
        self.c.execute('INSERT INTO visa_case_confirmed_decisions VALUES(1)')
        with self.assertRaises(ValueError):
            self.archive()

    def test_document_submission_blocks_even_if_case_is_draft(self):
        self.c.execute('CREATE TABLE visa_immi_submissions(visa_case_id INTEGER)')
        self.c.execute('INSERT INTO visa_immi_submissions VALUES(1)')
        with self.assertRaises(ValueError):
            self.archive()

    def test_current_result_authority_blocks_even_when_case_row_is_pending(self):
        self.c.execute('CREATE TABLE visa_result_status_current(visa_case_id INTEGER,effective_result TEXT)')
        self.c.execute("INSERT INTO visa_result_status_current VALUES(1,'Granted')")
        with self.assertRaises(ValueError):
            self.archive()

    def enable_sync(self):
        from business_changes.schema import install
        self.c.execute('PRAGMA foreign_keys=ON')
        self.c.execute('BEGIN')
        install(self.c)
        self.c.execute('CREATE TABLE system_settings(key TEXT PRIMARY KEY,value TEXT)')
        self.c.execute("INSERT INTO system_settings VALUES('business_change_sync_v1','enabled')")
        self.c.commit()

    def test_business_change_scopes_include_case_student_and_overview_only_once(self):
        from business_changes.contracts import Subject
        from business_changes.versions import version_of
        self.enable_sync()
        with self.c:
            self.c.execute('BEGIN IMMEDIATE')
            self.archive()
            self.archive()
        self.assertEqual(1, self.c.execute('SELECT count(*) FROM business_change_events').fetchone()[0])
        for subject in (Subject('visa_case','1'), Subject('student','S1'),
                        Subject('dashboard','visa_cases'), Subject('dashboard','workflow'),
                        Subject('application_cycle','7')):
            self.assertEqual(1, version_of(self.c,subject))

    def test_business_change_and_audit_share_rollback_boundary(self):
        self.enable_sync()
        self.c.execute('BEGIN IMMEDIATE')
        self.archive()
        self.c.rollback()
        self.assertIsNone(self.c.execute('SELECT archived_at FROM visa_cases WHERE id=1').fetchone()[0])
        self.assertEqual(0, self.c.execute('SELECT count(*) FROM visa_document_audit').fetchone()[0])
        self.assertEqual(0, self.c.execute('SELECT count(*) FROM business_change_events').fetchone()[0])

    def test_audit_failure_rolls_back_archive(self):
        self.c.executescript("CREATE TRIGGER reject_audit BEFORE INSERT ON visa_document_audit BEGIN SELECT RAISE(ABORT,'synthetic audit failure'); END;")
        with self.assertRaises(sqlite3.IntegrityError):
            self.archive()
        self.assertIsNone(self.c.execute('SELECT archived_at FROM visa_cases WHERE id=1').fetchone()[0])

    def test_caller_rollback_restores_case_and_audit(self):
        self.c.execute('BEGIN')
        self.archive()
        self.c.rollback()
        self.assertIsNone(self.c.execute('SELECT archived_at FROM visa_cases WHERE id=1').fetchone()[0])
        self.assertEqual(0, self.c.execute('SELECT count(*) FROM visa_document_audit').fetchone()[0])


class VisaCaseToolbarTests(unittest.TestCase):
    def test_both_visa_case_surfaces_keep_sync_status_without_manual_buttons(self):
        from business_change_sync import BusinessChangeSyncMixin
        c = sqlite3.connect(':memory:')
        self.addCleanup(c.close)
        c.row_factory = sqlite3.Row
        c.executescript("CREATE TABLE visa_cases(id,student_id,application_cycle_id,archived_at); INSERT INTO visa_cases VALUES(1,'S1',7,NULL);")
        class Handler(BusinessChangeSyncMixin):
            user = {}; query = {}
            def business_change_runtime(self):
                return {'db':c, 'esc':escape, 'can_access_module':lambda *args:True,
                        'preview_dialog_html':lambda:'<dialog>preview</dialog>'}
            def student_visa_case_detail(self,*args,**kwargs):return '<main>student</main>'
            def visa_case_workspace(self,*args,**kwargs):return '<main>independent</main>'
            def visa_case_active_tab(self):return 'info_collection'
            def visa_case_normalized_tab(self,*args):return 'material_checklist'
        def read(db, scopes, *, can_read, load, minimum_versions):
            return load(c,scopes)
        for surface in ('student_visa_case','visa_case_workspace'):
            with self.subTest(surface=surface), patch('business_change_sync.read_snapshot', side_effect=read):
                html = ''.join(Handler().business_change_case_packet(surface,1,student_id='S1')['fragments'].values())
                self.assertIn('data-business-sync-status',html)
                self.assertIn('data-business-sync-endpoint',html)
                self.assertNotIn('data-business-sync-refresh',html)
                self.assertNotIn('data-business-sync-discard-current',html)


if __name__ == '__main__':
    unittest.main()
