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
from prior_materials import INTENT_SQL, engagement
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

    def upload(self, sid, module, files, cycle_id=None):
        body = b'--batch\r\nContent-Disposition: form-data; name="csrf"\r\n\r\ncsrf\r\n'
        if cycle_id is not None:
            body += f'--batch\r\nContent-Disposition: form-data; name="application_cycle_id"\r\n\r\n{cycle_id}\r\n'.encode()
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
            active = self.db.one(
                "SELECT id FROM application_cycles WHERE student_id=? ORDER BY sequence_no DESC LIMIT 1",
                (sid,),
            )[0]
            with self.db.read_snapshot() as connection:
                self.assertEqual(active, engagement(connection, sid).current_cycle_id)
            other = 'transfer' if intent=='progression' else 'progression'
            self.advance(sid,other)
            with self.db.read_snapshot() as connection:
                self.assertIsNone(engagement(connection, sid).current_cycle_id)
            later = self.db.one(
                "SELECT id FROM application_cycles WHERE student_id=? ORDER BY sequence_no DESC LIMIT 1", (sid,),
            )[0]
            self.assertEqual(self.upload(sid,'visa',[('visa.txt','test')]),403)
            for module in ('offer','coe','visa'):
                page = self.h.prior_material_panel(sid, module)
                self.assertIn(f'name="application_cycle_id" value="{active}"', page)
                self.assertIn(f'name="application_cycle_id" value="{later}"', page)
                self.assertEqual(303, self.upload(sid,module,[(module+'.txt','SYNTHETIC original')],cycle_id=later))
                self.assertEqual((later, other), tuple(self.db.one(
                    'SELECT first_cycle_id,intake FROM prior_materials WHERE student_id=? AND module=?',
                    (sid, module),
                )))
            self.assertEqual(403, self.upload('701','visa',[('foreign.txt','test')],cycle_id=later))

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

    def test_legacy_transfer_scope_and_display_only_coe_labels(self):
        self.student('711', 'initial')
        self.advance('711', 'transfer')
        cycle = self.db.one("SELECT id FROM application_cycles WHERE student_id='711' AND cycle_type='transfer'")[0]
        for module in ('offer', 'coe', 'visa'):
            self.assertIn(f'name="application_cycle_id" value="{cycle}"', self.h.prior_material_panel('711', module))
        self.assertEqual(303, self.upload('711','coe',[('original.txt','SYNTHETIC only')],cycle_id=cycle))
        row = self.db.one("SELECT id FROM prior_materials WHERE student_id='711'")
        self.h.form = {'kind':'LetterOfConfirmation'}
        pending = self.h.prior_material_panel('711','coe')
        self.assertIn('value="LetterOfConfirmation"', pending)
        self.assertIn('Letter of Confirmation', pending)
        self.assertEqual(303, self.h.prior_material_action('POST','711','coe','review',str(row['id'])))
        self.assertIn('已核对 · Letter of Confirmation', self.h.prior_material_panel('711','coe'))
        self.assertEqual('LetterOfConfirmation', self.db.one('SELECT kind FROM prior_materials WHERE id=?', (row['id'],))[0])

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

    def upload_extracted_values(self, sid, module, kind, values):
        extraction = json.dumps({'kind': kind, 'values': values, 'source': 'test OCR'})
        with patch('prior_materials.extract', return_value=(kind, extraction)):
            self.assertEqual(self.upload(sid, module, [('prior.txt', 'test original')]), 303)
        return str(self.db.one('SELECT max(id) FROM prior_materials')[0])

    def test_prior_coe_archive_hides_fields_and_preserves_extracted_values(self):
        self.student('708', 'transfer')
        documents = (
            ('CAAW', {'coe_provider': 'Prior School', 'coe_course': 'Prior Course',
                      'coe_number': 'PRIOR1'}, 'caaw_welfare_start_date'),
            ('COE', {'coe_provider': 'Prior School', 'coe_number': 'PRIOR2',
                     'coe_issued_date': 'OCR unreadable'}, 'coe_start_date'),
            ('OSHC', {'oshc_policy_issue_date': 'OCR unreadable'}, 'oshc_commencement_date'),
        )
        for kind, hidden, date_field in documents:
            with self.subTest(kind=kind):
                values = {**hidden, date_field: '2026-01-29'}
                rid = self.upload_extracted_values('708', 'coe', kind, values)
                panel = self.h.prior_material_panel('708', 'coe')
                record = panel.split(f'id="prior-coe-{rid}"', 1)[1].split('</article>', 1)[0]
                self.assertNotIn('其他类型字段', record)
                for field in hidden:
                    if field == 'coe_course':
                        self.assertIn('data-prior-review-for="COE" hidden><label>课程名称<input disabled', record)
                    else:
                        self.assertNotIn(f'name="{field}"', record)
                self.assertIn(f'name="{date_field}" value="29/01/2026"', record)
                self.h.form = {'kind': kind, date_field: '13/02/2026'}
                self.assertEqual(self.h.prior_material_action('POST', '708', 'coe', 'review', rid), 303)
                row = self.db.one('SELECT extracted_json, reviewed_json FROM prior_materials WHERE id=?', (rid,))
                self.assertEqual(json.loads(row['extracted_json'])['values'], values)
                self.assertEqual(json.loads(row['reviewed_json']), {**hidden, date_field: '2026-02-13'})
                self.assertIn('13/02/2026', self.h.prior_material_panel('708', 'coe', True))

    def test_prior_offer_and_visa_dates_validate_save_and_redisplay(self):
        self.student('709', 'progression')
        documents = (
            ('offer', 'Offer', 'offer_date', 'course_start_date', '录取日期'),
            ('visa', 'Visa', 'visa_grant_date', 'visa_expiry_date', '签发日期'),
        )
        for module, kind, date_field, blankable_date, label in documents:
            with self.subTest(module=module):
                values = {date_field: '2026-01-29', blankable_date: '2026-02-13'}
                rid = self.upload_extracted_values('709', module, kind, values)
                self.assertIn(f'name="{date_field}" value="29/01/2026"', self.h.prior_material_panel('709', module))
                self.h.form = {date_field: '31/02/2026'}
                self.assertEqual(self.h.prior_material_action('POST', '709', module, 'review', rid), 422)
                row = self.db.one('SELECT reviewed_json FROM prior_materials WHERE id=?', (rid,))
                self.assertIsNone(row['reviewed_json'])
                self.h.form = {date_field: '14/03/2026', blankable_date: ''}
                self.assertEqual(self.h.prior_material_action('POST', '709', module, 'review', rid), 303)
                row = self.db.one('SELECT reviewed_json FROM prior_materials WHERE id=?', (rid,))
                self.assertEqual(json.loads(row['reviewed_json']), {date_field: '2026-03-14', blankable_date: ''})
                self.assertIn(f'{label} 14/03/2026', self.h.prior_material_panel('709', module))

    def test_prior_review_type_change_saves_only_fields_for_selected_type(self):
        self.student('710', 'transfer')
        values = {'coe_course': 'Prior Course', 'coe_start_date': '2026-01-29'}
        rid = self.upload_extracted_values('710', 'coe', 'COE', values)
        self.h.form = {'kind': 'CAAW', 'coe_course': '', 'coe_start_date': 'not a date',
                       'caaw_welfare_start_date': '13/02/2026'}
        self.assertEqual(self.h.prior_material_action('POST', '710', 'coe', 'review', rid), 303)
        row = self.db.one('SELECT kind, reviewed_json FROM prior_materials WHERE id=?', (rid,))
        self.assertEqual(row['kind'], 'CAAW')
        self.assertEqual(json.loads(row['reviewed_json']), {**values, 'caaw_welfare_start_date': '2026-02-13'})
