"""Exercise first engagement evidence with an isolated migrated DB and local files."""
import io
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import app
import application_cycle as cycles
from database import Database
from nas import NasManager, STANDARD_FOLDERS
from prior_materials import INTENT_SQL
from tests.test_student_case_phase2_transfer import _service_fixture_template


class LocalStorage(NasManager):
    def active_root(self):
        return self.db.path.parent

    def require_ready(self):
        return self.active_root()


class PriorMaterialTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        path = self.root / 'test.db'
        _service_fixture_template().copy_to(path)
        self.db = Database(path)
        with self.db.transaction() as conn:
            conn.execute("ALTER TABLE students ADD COLUMN deleted_at TEXT")
        self.enterContext(patch.multiple(app, db=self.db, nas=LocalStorage(self.db)))
        h = self.h = object.__new__(app.CRMHandler)
        h.user = dict(id=1, username='admin', role_name='Admin', permissions_json='["*"]')
        h.csrf = 'csrf'
        h.student_detail_row = lambda sid: self.db.one('SELECT * FROM students WHERE student_id=?',(sid,))
        h.flash_redirect = lambda url, msg: 303
        h.error_page = lambda message, status: status
        h.send_response = lambda status: self.assertEqual(status, 200)
        h.send_header = lambda *args: None
        h.end_headers = lambda: None

    def student(self, sid, intent, parent=False):
        for category in STANDARD_FOLDERS:
            (self.root / sid / category).mkdir(parents=True)
        token = 'manual'
        data = json.dumps(dict(manual_application_intent=intent))
        if parent:
            link = app.secure_parent_form_service().create_link(
                1, 'test', 1, intake_type='new_student_' + intent)
            token, data = link.token, '{}'
        with self.db.transaction() as conn:
            conn.execute("""INSERT INTO students(student_id,source_token,form_data_json,folder_path)
                VALUES(?,?,?,?)""",(sid,token,data,str(self.root/sid)))
            if parent:
                conn.execute('UPDATE parent_form_tokens SET submitted_at=?,student_id=? WHERE token=?',
                             (app.now_iso(),sid,token))
            cycles.create_student_cycle(conn,sid,'initial',app.now_iso(),1)
            self.assertEqual(conn.execute(f'SELECT {INTENT_SQL} FROM students s WHERE student_id=?',
                                          (sid,)).fetchone()[0], intent)

    def advance(self, sid, new_kind=None, outcome='completed'):
        with self.db.transaction() as conn:
            current = conn.execute('SELECT max(id) FROM application_cycles WHERE student_id=?',(sid,)).fetchone()[0]
            stamp = app.now_iso()
            cycles.close_cycle(conn,current,outcome,stamp,1)
            if new_kind:
                case_id = conn.execute("""INSERT INTO student_cases(student_id,case_type,sequence_no,
                    created_by,created_at,updated_by,updated_at) VALUES(?,?,1,1,?,1,?)""",
                    (sid,new_kind,stamp,stamp)).lastrowid
                cycles.create_student_cycle(conn,sid,new_kind,stamp,1,source_student_case_id=case_id)

    def upload(self, sid, module, files):
        body = b'--batch\r\nContent-Disposition: form-data; name="csrf"\r\n\r\ncsrf\r\n'
        for name, text in files:
            body += (f'--batch\r\nContent-Disposition: form-data; name="file"; filename="{name}"'
                     f'\r\nContent-Type: text/plain\r\n\r\n{text}\r\n').encode()
        body += b'--batch--\r\n'
        self.h.headers = {'Content-Type':'multipart/form-data; boundary=batch','Content-Length':str(len(body))}
        self.h.rfile = io.BytesIO(body)
        self.assertTrue(self.h.check_csrf())
        return self.h.prior_material_action('POST',sid,module,'upload')

    def test_five_combinations_and_case_takeover(self):
        self.student('701','initial')
        self.assertFalse(self.h.prior_material_panel('701','offer'))
        for sid,intent in [('702','transfer'),('703','progression')]:
            self.student(sid,intent,parent=intent=='progression')
            for tab in ('offer','coe','visa'):
                self.assertIn(f'/prior/{tab}/upload',self.h.prior_material_panel(sid,tab))
            self.advance(sid,intent,'superseded_by_'+intent)
            self.assertIn('/prior/visa/upload',self.h.prior_material_panel(sid,'visa'))
            other = 'transfer' if intent=='progression' else 'progression'
            self.advance(sid,other)
            self.assertFalse(self.h.prior_material_panel(sid,'visa'))
            self.assertEqual(self.upload(sid,'visa',[('visa.txt','test')]),403)

    def test_closed_archive_keeps_records_and_rejects_foreign_access(self):
        self.student('704','transfer')
        self.student('705','progression')
        self.advance('704')
        files = [('coe.txt','Confirmation of Enrolment\nCoE Code: A123456'),
                 ('coe2.txt','Confirmation of Enrolment\nCoE Code: B123456'),
                 ('oshc.txt','Overseas Student Health Cover OSHC\nMedibank\nPolicy number: 12345678')]
        self.assertEqual(self.upload('704','coe',files),303)
        rows = self.db.all('SELECT * FROM prior_materials ORDER BY id')
        self.assertEqual([r['kind'] for r in rows],['COE','COE','OSHC'])
        self.assertIn('12345678',rows[2]['extracted_json'])
        self.assertEqual(self.db.one("SELECT outcome FROM application_cycles WHERE student_id='704'")[0],'completed')
        rid = str(rows[0]['id'])
        self.h.form = {'kind':'COE','coe_number':'A123456'}
        action = self.h.prior_material_action
        self.assertEqual(action('POST','704','coe','review',rid),303)
        self.assertEqual(action('POST','704','coe','review',rid),422)
        self.assertEqual(action('GET','705','coe','download',rid),404)
        self.assertEqual(action('GET','704','visa','preview',rid),404)
        self.h.form = {'reason':'incorrect file'}
        self.assertEqual(action('POST','704','coe','void',rid),303)
        self.assertEqual(self.upload('704','coe',[files[0]]),303)
        self.assertEqual(self.db.one('SELECT count(*) FROM prior_materials WHERE voided_at IS NULL')[0],3)
        self.advance('704','progression')
        self.assertNotIn('/upload',self.h.prior_material_panel('704','coe',True))
        self.assertIn('incorrect file',self.h.prior_material_panel('704','coe',True))
        for operation in ('preview','download'):
            self.h.wfile = io.BytesIO()
            action('GET','704','coe',operation,rid)
            self.assertEqual(self.h.wfile.getvalue(),files[0][1].encode())
        self.h.user = {}
        self.assertEqual(action('GET','704','coe','preview',rid),403)
        with self.assertRaises(sqlite3.IntegrityError), self.db.transaction() as conn:
            conn.execute('DELETE FROM prior_materials')

    def test_existing_insurance_and_visa_do_not_create_business_events(self):
        self.student('706','progression')
        def snapshot():
            return {table:[tuple(r) for r in self.db.all('SELECT * FROM '+table)]
                    for table in ('application_cycles','offers','coe_oshc','visa_cases','visas','payments','student_documents')}
        self.db.execute("INSERT INTO offers(student_id,school_name,offer_file_path) VALUES('706','Target','new.pdf')")
        before = snapshot()
        self.assertEqual(self.upload('706','offer',[('offer.txt','School: Previous College')]),303)
        self.assertEqual(self.upload('706','visa',[('visa.txt','Student (subclass 500)\nDate of grant: 01/01/2026')]),303)
        self.assertEqual(self.upload('706','coe',[('oshc.txt','OSHC\nPolicy number: 12345678')]),303)
        self.assertIn('Subclass 500', self.h.prior_material_panel('706','visa'))
        self.assertEqual(before,snapshot())

    def test_batch_focus_time_controls_and_review_order(self):
        self.student('707','progression')
        self.h.flash_redirect = lambda url, msg: url
        files = [('old.txt','Confirmation of Enrolment\nCoE Code: B123456'),
                 ('other.txt','Overseas Student Health Cover OSHC\nPolicy number: 12345678')]
        with patch('prior_materials.now_iso',return_value='2026-12-17T02:04:46+00:00'):
            url = self.upload('707','coe',files)
        first, second = self.db.all('SELECT id FROM prior_materials ORDER BY id')
        self.assertTrue(url.endswith(f'#prior-coe-{first[0]}'))
        html = self.h.prior_material_panel('707','coe')
        self.assertEqual(html.count('class="prior-review" open'),1)
        self.assertEqual(html.count('17/12/2026 13:04'),2)
        self.assertEqual(html.count('class="secondary button-link compact"'),4)
        self.h.form = {'kind':'COE','coe_number':'B123456'}
        url = self.h.prior_material_action('POST','707','coe','review',str(first[0]))
        self.assertTrue(url.endswith(f'#prior-coe-{second[0]}'))
        html = self.h.prior_material_panel('707','coe')
        self.assertLess(html.index('other.txt'),html.index('old.txt'))
        self.assertIn('<details class="prior-reviewed">',html)
        self.assertNotIn('class="prior-reviewed" open',html)
        self.assertNotIn('id="prior-coe-',self.h.prior_material_panel('707','coe',True))
