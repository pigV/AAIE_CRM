"""Regression cases for the approved December Visa feedback, with synthetic SQLite."""
import json
import unittest
from tests import test_business_change_visa_authority as authority_fixture
import visa_documents_candidate as docs
from visa_document_lifecycle import case_projection


class RetainedDecisionTests(unittest.TestCase):
    def setUp(self):
        self.f=authority_fixture.VisaAuthorityTests();self.f.setUp();self.addCleanup(self.f.doCleanups)
        self.f.enable_sync();self.c=self.f.c;self.actor=self.f.f.actor
        self.c.execute('ALTER TABLE visa_cases ADD COLUMN visa_type TEXT')
        self.c.execute("ALTER TABLE visa_cases ADD COLUMN case_type TEXT DEFAULT 'Student Visa'")
        self.c.execute("UPDATE visa_cases SET visa_type='500 Student Visa' WHERE id=1")
        self.c.execute("UPDATE visa_cases SET visa_type='590 Guardian Visa',application_cycle_id=7 WHERE id=2")
        d=docs.register_document(self.c,1,file_path='/synthetic/grant.pdf',original_name='Grant.pdf',version=1,
            sha256='a'*64,category='grant_letter',**self.actor)
        self.x=docs.save_extraction(self.c,1,d['id'],text='IMMI Grant Notification\nDate of grant: 20 January 2025\nLength of stay: Until 15 March 2030',**self.actor)
        self.values=json.loads(self.x['proposed_json'])

    def retained(self,case_id=2,kind='grant',date='2025-01-20'):
        self.c.execute('''INSERT INTO visa_decision_events(application_cycle_id,student_id,visa_case_id,
            decision_type,decision_date,confirmed_at,decision_source,idempotency_key,recorded_by_user_id)
            VALUES(7,'S1',?,?,?,?, 'visa_record','old-decision',1)''',(case_id,kind,date,self.actor['occurred_at']))
        self.c.execute("UPDATE application_cycles SET status='closed',outcome='granted' WHERE id=7")

    def confirm(self):return docs.confirm_letter(self.c,1,self.x['id'],values=self.values,**self.actor)

    def test_guardian_retained_cycle_does_not_block_explicit_student_confirmation_or_duplicate_history(self):
        self.retained();before=[tuple(r) for r in self.c.execute('SELECT * FROM visa_decision_events')]
        first=self.confirm();self.assertIsNone(first['canonical_event_id'])
        self.assertEqual('Granted',case_projection(self.c,1,read_text=lambda d:'')['result_status'])
        self.assertEqual('2030-03-15',case_projection(self.c,1,read_text=lambda d:'')['official_decision']['expiry_date'])
        self.assertEqual(first,self.confirm())
        self.assertEqual(before,[tuple(r) for r in self.c.execute('SELECT * FROM visa_decision_events')])
        self.assertEqual(1,self.c.execute('SELECT count(*) FROM visa_case_confirmed_decisions').fetchone()[0])
        self.assertEqual(0,self.c.execute('SELECT count(*) FROM visas').fetchone()[0])

    def test_same_case_same_retained_decision_reuses_event_without_extra_visa_record(self):
        self.retained(case_id=1)
        result=self.confirm();self.assertEqual(1,result['canonical_event_id'])
        self.assertEqual('Granted',case_projection(self.c,1,read_text=lambda d:'')['result_status'])
        self.assertEqual(0,self.c.execute('SELECT count(*) FROM visas').fetchone()[0])

    def test_other_student_case_and_changed_date_still_reject_without_partial_writes(self):
        self.c.execute("UPDATE visa_cases SET visa_type='500 Student Visa' WHERE id=2")
        for case,date in [(2,'2025-01-20'),(1,'2025-01-19')]:
            with self.subTest(case=case,date=date):
                self.c.execute('DELETE FROM visa_decision_events');self.retained(case_id=case,date=date)
                before='\n'.join(self.c.iterdump())
                with self.assertRaises(ValueError):self.confirm()
                self.assertEqual(before,'\n'.join(self.c.iterdump()))

class OverviewDateTests(unittest.TestCase):
    def test_overview_uses_same_saved_official_expiry_as_detail_without_opening_files(self):
        from contextlib import nullcontext
        from types import SimpleNamespace
        from unittest.mock import patch
        from visa_workspace_candidate import VisaWorkspaceCandidateMixin
        h=object.__new__(VisaWorkspaceCandidateMixin)
        h._visa_runtime=lambda:{'db':SimpleNamespace(one=lambda *args:True)}
        h._visa_read_scope=lambda:nullcontext(None)
        projection={'result_status':'Granted','official_decision':{'expiry_date':'2030-03-15'},'documents':[]}
        with patch('visa_document_lifecycle.case_projection',return_value=projection) as read,patch('business_changes.runtime.enabled',return_value=False):
            result=h._visa_display_case({'id':1,'status':'Granted','expiry_date':None})
        self.assertEqual('2030-03-15',result['expiry_date'])
        self.assertEqual('',read.call_args.kwargs['read_text']({}))

class PreviewPageTests(unittest.TestCase):
    def test_independent_word_page_two_uses_existing_word_pagination(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from types import SimpleNamespace
        import io
        from visa_workspace_candidate import VisaWorkspaceCandidateMixin
        with TemporaryDirectory(dir=Path(__file__).parents[1]/'STAGING_DATA/tmp') as area:
            root=Path(area);source=root/'multi.docx';source.write_bytes(b'synthetic Word bytes')
            image=root/'preview.png';image.write_bytes(b'PNG page 2')
            h=object.__new__(VisaWorkspaceCandidateMixin);h.query={'page':['2']};h._visa_allowed=lambda:True
            doc={'id':4,'visa_case_id':5,'original_name':'multi.docx','file_path':str(source)}
            db=SimpleNamespace(one=lambda sql,args: {'id':5,'student_id':None} if 'FROM visa_cases' in sql else doc)
            requested=[]
            h._visa_runtime=lambda:{'db':db,'PREVIEW_DIR':root,'docx_preview_page_count':lambda data:3,
                'make_preview':lambda *args,**kwargs:requested.append(kwargs['page']) or image,
                'mimetypes':__import__('mimetypes')}
            h._visa_document_path=lambda *args:source;headers={};h.wfile=io.BytesIO()
            h.send_response=lambda status:None;h.send_header=lambda name,value:headers.update({name:value});h.end_headers=lambda:None
            h.visa_case_document_preview('GET',5,4)
            self.assertEqual([2],requested);self.assertEqual('3',headers['X-Preview-Page-Count'])
            self.assertEqual('2',headers['X-Preview-Page'])

class FilenameRulesTests(unittest.TestCase):
    def test_reported_salary_lease_and_leasing_names_choose_current_case_items(self):
        import ast,re
        from pathlib import Path
        source=ast.parse((Path(__file__).parents[1]/'app.py').read_text())
        methods=[n for c in source.body if isinstance(c,ast.ClassDef) and c.name=='CRMLegacyHandler'
            for n in c.body if isinstance(n,ast.FunctionDef) and
            (n.name.startswith('visa_material_') or n.name=='suggest_visa_material_item_for_filename')]
        module=ast.Module(body=[ast.ClassDef(name='H',bases=[],keywords=[],body=methods,decorator_list=[])],type_ignores=[])
        env={'re':re,'Path':Path};exec(compile(ast.fix_missing_locations(module),'real-filename-classifier','exec'),env)
        h=env['H']();items=[{'id':1,'material_name':'Salary'},{'id':2,'material_name':'Lease Agreement'}]
        for name,expected in [('up Spouse-Bank Account Transaction Details_Salary.pdf',1),
            ('up Spouse-House Leasing Contract 601.pdf',2),('House and Premises Lease Contract_A1.pdf',2)]:
            with self.subTest(name=name):self.assertEqual(expected,h.suggest_visa_material_item_for_filename(name,items)['item_id'])

class OverviewTypeTests(unittest.TestCase):
    def test_legacy_guardian_visa_type_overrides_default_student_case_type(self):
        from visa_overview_ui import visa_case_type_label
        self.assertEqual('590 Guardian Visa',visa_case_type_label({'case_type':'Student Visa','visa_type':'590 Guardian Visa','visa_subclass':None}))

class IndependentFragmentLinksTests(unittest.TestCase):
    def test_background_fragment_links_do_not_depend_on_full_page_rewriter(self):
        from visa_workspace_candidate import VisaWorkspaceCandidateMixin
        class Parent:
            def visa_case_return_path(self,student_id,case_id,tab_key='',anchor='',material_filter=''):
                return f'/students/{student_id}/visa-cases/{case_id}?visa_tab={tab_key}#{anchor}'
        class H(VisaWorkspaceCandidateMixin,Parent):pass
        h=H()
        self.assertEqual('/visa-management/cases/62/workspace?visa_tab=visa_result#visa-result',
            h.visa_case_return_path('',62,'visa_result','visa-result'))
        self.assertEqual('/students/S1/visa-cases/62?visa_tab=visa_result#visa-result',
            h.visa_case_return_path('S1',62,'visa_result','visa-result'))

class IndependentFragmentFormTests(unittest.TestCase):
    def test_fragment_rewrites_verified_case_attributes_without_touching_other_cases_or_text(self):
        from visa_workspace_candidate import VisaWorkspaceCandidateMixin
        h=object.__new__(VisaWorkspaceCandidateMixin);h._visa_independent_case_id=62
        original='<a href="/students//visa-cases/62?visa_tab=visa_result">Result</a><form action="/students//visa-cases/62/evidence"></form><a href="/students//visa-cases/63">Other</a><p>/students//visa-cases/62</p>'
        html=h._visa_case_render('Case',original,fragment_only=True)
        self.assertIn('href="/visa-management/cases/62/workspace?visa_tab=visa_result"',html)
        self.assertIn('action="/visa-management/cases/62/applicant/evidence"',html)
        self.assertIn('href="/students//visa-cases/63"',html)
        self.assertIn('<p>/students//visa-cases/62</p>',html)
