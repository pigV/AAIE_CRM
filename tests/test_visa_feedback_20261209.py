"""Exercise sorting with real SQLite rows and actual overview/archival rendering."""
from contextlib import nullcontext
from html import unescape
import sqlite3
from types import SimpleNamespace
import unittest
from urllib.parse import urlsplit, parse_qs
from tests import test_visa_overview_badges as badges_fixture
from tests import test_visa_case_lifecycle as archive_fixture
from visa_workspace_candidate import VisaWorkspaceCandidateMixin


class OverviewSortingTests(unittest.TestCase):
    def setUp(self):
        self.c=sqlite3.connect(':memory:');self.c.row_factory=sqlite3.Row;self.addCleanup(self.c.close)
        self.c.executescript('''CREATE TABLE visa_applicants(id,name,email);
          CREATE TABLE students(student_id,passport_first_name,passport_last_name,current_status);
          CREATE TABLE visa_cases(id INTEGER PRIMARY KEY,student_id,applicant_id,applicant_name,visa_subclass,case_type,
             archived_at,updated_at,created_at,status,expiry_date);
          INSERT INTO students VALUES('S1','alice','Chen','Active'),('S2','Bob','Zhang','Active');
          INSERT INTO visa_applicants VALUES(1,'Charlie Independent','demo@example.test');
          INSERT INTO visa_cases VALUES(1,'S2',NULL,'Bob','500','Student Visa',NULL,'2026-12-09','2026-01-01','Draft','2030-01-01'),
          (2,'S1',NULL,'alice','500','Student Visa',NULL,'2026-12-08','2026-01-01','Draft','2028-01-01'),
          (3,NULL,1,'Charlie','590','Guardian Visa',NULL,NULL,'2026-12-07','Draft',NULL),
          (4,'S1',NULL,'Archived','500','Student Visa','archived','2026-12-10','2026-01-01','Draft','2027-01-01');''')
        self.h=object.__new__(VisaWorkspaceCandidateMixin);self.h.query={}
        self.h._visa_runtime=lambda:{'db':SimpleNamespace(one=lambda sql,*a:self.c.execute(sql,*a).fetchone(),all=lambda sql,args:self.c.execute(sql,args).fetchall())}
        self.h._visa_display_case=lambda row:dict(row)
    def ids(self,sort,order,**filters):
        self.h.query={k:[v] for k,v in dict(sort=sort,order=order,**filters).items()}
        return [r['id'] for r in self.h.visa_management_case_rows()]
    def test_names_sort_case_insensitively_in_both_directions_including_independent(self):
        self.assertEqual([2,1,3],self.ids('student','asc'))
        self.assertEqual([3,1,2],self.ids('student','desc'))
    def test_expiry_uses_projected_official_date_and_keeps_empty_last_both_directions(self):
        self.h._visa_display_case=lambda row:dict(dict(row),expiry_date='2027-01-01' if row['id']==1 else row['expiry_date'])
        self.assertEqual([1,2,3],self.ids('expiry','asc'))
        self.assertEqual([2,1,3],self.ids('expiry','desc'))
    def test_recent_uses_creation_fallback_and_retains_filters(self):
        self.assertEqual([3,2,1],self.ids('recent','asc'))
        self.assertEqual([1,2,3],self.ids('recent','desc'))
        self.assertEqual([2],self.ids('student','asc',q='alice'))
        self.assertEqual([3],self.ids('student','asc',subclass='590',status='Draft'))
    def test_invalid_sort_input_defaults_safely_without_database_writes(self):
        before='\n'.join(self.c.iterdump())
        self.assertEqual([1,2,3],self.ids('id;DROP TABLE visa_cases','invalid'))
        self.assertEqual(before,'\n'.join(self.c.iterdump()))
    def test_sort_and_status_filter_precede_200_row_limit(self):
        for i in range(10,215):
            self.c.execute("INSERT INTO visa_cases(id,applicant_name,updated_at,created_at,status,expiry_date) VALUES(?,?,'2026-01-01','2026-01-01','Draft','2026-01-01')",(i,'Zulu'))
        self.c.execute("UPDATE visa_cases SET applicant_name='Aardvark',expiry_date='2025-01-01' WHERE id=214")
        self.assertEqual(214,self.ids('expiry','asc')[0]);self.assertEqual(200,len(self.ids('expiry','asc')))
        self.h._visa_display_case=lambda row:dict(dict(row),status='Granted' if row['id']==214 else 'Draft')
        self.assertEqual([214],self.ids('expiry','asc',status='Granted'))


class OverviewControlsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):badges_fixture.VisaOverviewBadgeTests.setUpClass()
    def test_sort_links_and_refresh_endpoint_preserve_search_and_order(self):
        h=badges_fixture.VisaOverviewBadgeTests.Harness();h.rows=[dict(id=1,passport_first_name='alice',passport_last_name='Bob',student_id='S1',case_type='Student Visa',visa_subclass='500',status='Draft',decision_status='Pending',expiry_date='2028-01-01',updated_at='2026-12-09',created_at='2026-01-01')];h.query={'q':['alice & Bob'],'subclass':['500'],'status':['Draft'],'case_type':['Student Visa'],'sort':['expiry'],'order':['desc']}
        html=h.visa_management('GET',fragment_only=True)
        from html.parser import HTMLParser
        class Elements(HTMLParser):
            def __init__(self):super().__init__();self.elements=[]
            def handle_starttag(self,t,a):self.elements.append((t,dict(a)))
        e=Elements();e.feed(html)
        headers=[a for t,a in e.elements if t=='a' and a.get('data-visa-sort')]
        self.assertEqual({'student','expiry','recent'},{a['data-visa-sort'] for a in headers})
        expiry=next(a for a in headers if a['data-visa-sort']=='expiry')
        self.assertEqual({'q':['alice & Bob'],'subclass':['500'],'status':['Draft'],'case_type':['Student Visa'],'sort':['expiry'],'order':['asc']},
                         {k:v for k,v in parse_qs(urlsplit(expiry['href']).query).items() if v})
        endpoint=next(a['data-business-sync-endpoint'] for t,a in e.elements if 'data-business-sync-endpoint' in a)
        self.assertEqual(['expiry'],parse_qs(urlsplit(endpoint).query)['sort'])
        self.assertEqual(['desc'],parse_qs(urlsplit(endpoint).query)['order'])
        self.assertIn('aria-sort="descending"',html)
        for key, value in [('status','Draft'),('subclass','500'),('case_type','Student Visa')]:
            self.assertTrue(any(t=='input' and a.get('type')=='hidden' and a.get('name')==key and a.get('value')==value for t,a in e.elements),key)

    def test_delete_entry_uses_retained_case_facts_even_if_display_status_is_preparation(self):
        f=archive_fixture.VisaCaseArchiveTests();f.setUp();self.addCleanup(f.doCleanups)
        h=object.__new__(VisaWorkspaceCandidateMixin);h.user={'id':1};h.csrf='fixture';h.query={}
        h._visa_runtime=lambda:{'can_save_visa_record':lambda u:True}
        h._visa_fact_read_scope=lambda:nullcontext(f.c)
        for status in ('Lodged','Granted','Refused','Withdrawn'):
            f.c.execute('UPDATE visa_cases SET status=? WHERE id=1',(status,))
            displayed=dict(f.c.execute('SELECT * FROM visa_cases WHERE id=1').fetchone())
            displayed['status']='Information Collection'
            with self.subTest(retained_status=status):
                self.assertEqual('',h.visa_case_archive_form_html(displayed))

    def test_list_offers_reason_and_confirmation_only_for_eligible_drafts(self):
        f=archive_fixture.VisaCaseArchiveTests();f.setUp();self.addCleanup(f.doCleanups)
        h=object.__new__(VisaWorkspaceCandidateMixin);h.user={'id':1};h.csrf='fixture';h.query={}
        h._visa_runtime=lambda:{'can_save_visa_record':lambda u:True}
        h._visa_fact_read_scope=lambda:nullcontext(f.c)
        case=dict(f.c.execute('SELECT * FROM visa_cases WHERE id=1').fetchone())
        v=badges_fixture.VisaOverviewBadgeTests.Harness();v.query={};v.rows=[dict(case,passport_first_name='Bob',passport_last_name='Chen',case_type='Student Visa',visa_subclass='500',expiry_date='',updated_at='2026-12-09',created_at='2026-01-01')]
        v.visa_case_archive_form_html=h.visa_case_archive_form_html
        html=v.visa_management('GET',fragment_only=True)
        self.assertIn('删除误建案件',html);self.assertIn('name="reason"',html);self.assertIn('name="confirm_archive"',html)
        f.c.execute("UPDATE visa_cases SET status='Lodged' WHERE id=1")
        v.rows[0]['status']='Lodged'
        self.assertNotIn('value="1" required>确认删除',v.visa_management('GET',fragment_only=True))

class ArchivedEvidenceProtectionTests(unittest.TestCase):
    def test_staff_confirmed_outcome_material_blocks_direct_archive_of_raw_draft(self):
        from visa_document_lifecycle import active_documents
        for category in ('grant_letter','refusal_letter','withdrawal_confirmation'):
            with self.subTest(category=category):
                f=archive_fixture.VisaCaseArchiveTests();f.setUp();self.addCleanup(f.doCleanups)
                f.c.execute("INSERT INTO visa_document_audit(visa_case_id,document_id,action,after_json) VALUES(1,9,'document_category_selected',?)",
                            ('{"category":"'+category+'","confirmed":true}',))
                self.assertEqual(category,active_documents(f.c,1)[0]['authority_category'])
                with self.assertRaisesRegex(ValueError,'结果|删除'):f.archive()
                self.assertIsNone(f.c.execute('SELECT archived_at FROM visa_cases WHERE id=1').fetchone()[0])
    def test_unconfirmed_machine_category_does_not_become_an_official_outcome(self):
        f=archive_fixture.VisaCaseArchiveTests();f.setUp();self.addCleanup(f.doCleanups)
        f.c.execute("INSERT INTO visa_document_audit(visa_case_id,document_id,action,after_json) VALUES(1,9,'document_category_selected','{\"category\":\"grant_letter\",\"confirmed\":false}')")
        self.assertTrue(f.archive()['archived_at'])
