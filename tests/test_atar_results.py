import json
import sqlite3
import unittest
import atar_results as ar


class AtarTest(unittest.TestCase):
    def setUp(self):
        self.c = sqlite3.connect(':memory:')
        self.addCleanup(self.c.close)
        self.c.executescript("""create table schools(id integer primary key,website_url,state,deleted_at);
          insert into schools values(1,'www.example.edu.au','VIC',null);"""+ar.SCHEMA)
        self.p = dict(url='https://example.edu.au/2026/',sha='a'*64,media=[],pdf=False,
                      published='2026-01-10',text='Class of 2025. Median ATAR 85.4. 30% achieved an ATAR of 90 or above.')
        self.d = dict(id=1,years=['2026','2025','2024'],pages=[self.p],checked=[],errors=[],fetched='2026-12-13')

    def test_year_and_replay(self):
        for _ in range(2):
            ar.ingest(self.c,self.d)
        self.assertEqual(self.c.execute('select count(*) from atar_checks').fetchone()[0],3)
        self.assertEqual(self.c.execute('select year,metric,value,status from atar_evidence order by id').fetchall(),
                         [(2025,'median','85.4','Pending'),(2025,'≥90%','30','Pending')])

    def test_ambiguous(self):
        for t in ('Median ATAR 91','Class of 2026 Class of 2025 Median ATAR 91'):
            self.p['text']=t
            ar.ingest(self.c,self.d)
            self.assertFalse(list(self.c.execute('select 1 from atar_evidence')))

    def test_numbers(self):
        text = ('Median study score 36. 554 study scores of 40 and above. 104 students received an ATAR above 90. '
                'Over 10% of our Year 12 students received an ATAR above 90. More than 58% achieved an ATAR of 90 and above. '
                '8 students received an ATAR of 99 or above. 0% attained an ATAR of 95+. '
                'Four students attained the highest possible ATAR of 99.95. Average ATAR of 81.6. '
                '12 students received an ATAR. 18 Year 12 students. ATAR participation rate 82%.')
        self.assertEqual({(m,v) for m,v,_ in ar.extract(text)}, {('>90人','104'),('≥99人','8'),('≥95%','0'),
            ('perfect','4'),('highest','99.95'),('average','81.6'),('recipients','12'),('cohort','18'),('participation','82')})

    def test_reject_bad_inputs(self):
        for m,v in [('median','100'),('≥90%','110'),('perfect','2.5'),('highest','-1')]:
            with self.assertRaises(ValueError):
                ar.validate(m,v)
        for u in ['https://example.edu.au.evil.com','javascript:alert(1)','https://other.edu.au','http://example.edu.au']:
            self.assertFalse(ar.school_url(u,'example.edu.au'))
        self.p['url']='https://other.edu.au'
        with self.assertRaises(ValueError):
            ar.ingest(self.c,self.d)

    def test_review(self):
        with self.c:
            ar.ingest(self.c,self.d)
            ar.review(self.c,1,'Confirmed','tester','verified')
            ar.review(self.c,2,'Rejected','tester','scope')
            self.p['text']='Class of 2025 Median ATAR of 86'
            ar.ingest(self.c,self.d)
        with self.assertRaises(ValueError),self.c:
            self.c.execute('begin')
            ar.review(self.c,3,'Confirmed','tester','check')
        self.assertEqual(self.c.execute("select value from atar_evidence where status='Confirmed'").fetchone()[0],'85.4')
        with self.c:
            self.c.execute('begin')
            ar.review(self.c,3,'Replace','tester','correction')
        self.assertEqual(list(self.c.execute('select status from atar_evidence order by id')),[('Superseded',),('Rejected',),('Confirmed',)])
        self.assertEqual(self.c.execute('select count(*) from atar_review_history').fetchone()[0],4)

    def test_invalid_distributions(self):
        for case in [{'≥99%':20,'≥90%':10},{'perfect':1,'highest':98},{'median':93,'highest':87},
                     {'recipients':101,'cohort':100}]:
            with self.assertRaises(ValueError):
                ar.consistency(case)

    def test_original_language_and_ambiguous_count(self):
        s='Our 2026 Year 12 students celebrated. 13 per cent achieved an ATAR of 90 and above.'
        self.assertEqual([(m,v) for m,v,_ in ar.extract(s)],[('≥90%','13')])

    def test_snapshot(self):
        import atar_views as views
        from types import SimpleNamespace
        self.c.row_factory=sqlite3.Row
        db=SimpleNamespace(all=lambda *args:self.c.execute(*args).fetchall(),
                           one=lambda *args:self.c.execute(*args).fetchone())
        ar.ingest(self.c,self.d)
        self.assertFalse(ar.snapshot(db,1))
        ar.review(self.c,1,'Confirmed','tester','verified','VCE')
        data=ar.snapshot(db,1)
        self.assertNotIn('excerpt',data[0])
        self.assertIn('85.4',views.panel(data))
        self.assertNotIn('30%',views.panel(data))
        self.assertEqual('',views.comparison([{}]))
        other=[dict(data[0],year=2026,value='90')]
        pairs=[dict(atar=data),dict(atar=other,basic_info={'school_name':'<script>'})]
        self.assertNotIn('85.4',views.comparison(pairs))
        self.assertIn('&lt;script&gt;',views.comparison(pairs))
        self.assertIn('85.4',views.panel(data))

    def test_grid_labels_and_animated_counters(self):
        grid='Median Study Score 36 Students Achieving an ATAR of 99+ 18% Students Achieving an ATAR of 95+ 50% Students Achieving an ATAR of 90+ 68%'
        self.assertEqual([(m,v) for m,v,_ in ar.extract(grid)],[('≥99%','18'),('≥95%','50'),('≥90%','68')])
        self.assertFalse(list(ar.extract('0 Highest ATAR Score 0 % 0 students received an ATAR over 99 MEDIAN ATAR SCORE 0')))
        self.assertFalse(list(ar.extract('in the State’s top 1%, having achieved an ATAR of 99 or above')))
        self.assertFalse(list(ar.extract('Proxime Accessit to the Dux, who achieved an ATAR of 99.85')))

    def test_not_a_cohort_or_decimal_headcount(self):
        text='99.95 Three students achieved an ATAR of 99.95. We congratulate the 14 Year 12 students who achieved an ATAR of 90 and above.'
        self.assertEqual([(m,v) for m,v,_ in ar.extract(text)],[('perfect','3')])

    def test_verified_admin_session_required(self):
        self.c.executescript("""
          CREATE TABLE users(id,role_id,is_active,deleted_at);
          CREATE TABLE roles(id,name);
          CREATE TABLE sessions(token,user_id,csrf_token,expires_at);
          INSERT INTO users VALUES(1,1,1,null);
          INSERT INTO roles VALUES(1,'Admin');
          INSERT INTO sessions VALUES('test',1,'expected','2999-01-01T00:00:00+00:00');
        """)
        ar.ingest(self.c,self.d)
        actor=dict(id=1,_session_token='test')
        request=dict(evidence_id='1',decision='Confirmed',scope='VCE',reason='test',csrf='expected')
        with self.assertRaises(PermissionError):
            ar.authenticated_review(self.c,actor,dict(request,csrf='bad'))
        with self.assertRaises(PermissionError):
            ar.authenticated_review(self.c,dict(actor,id=5),request)
        with self.assertRaises(ValueError):
            ar.authenticated_review(self.c,actor,dict(request,scope=''))
        self.c.execute("update roles set name='Manager'")
        with self.assertRaises(PermissionError):
            ar.authenticated_review(self.c,actor,request)
        self.c.execute("update roles set name='Admin'")
        ar.authenticated_review(self.c,actor,request)
        self.assertEqual(self.c.execute("select count(*) from atar_review_history").fetchone()[0],1)
