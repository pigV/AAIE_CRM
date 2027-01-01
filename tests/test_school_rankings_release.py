"""Independent read-only release rehearsals and partial weekly recovery."""
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from datetime import datetime,timedelta

from school_rankings import snapshot, views, connect, enabled, stage, migrate, transition
from school_rankings.bundle import pack
from school_rankings.cadence import Schedule
from school_rankings.weekly import MELBOURNE, due
from tools import school_ranking_weekly as runner


class ReleaseTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.path = self.root / 'ranking-public'
        self.db = sqlite3.connect(':memory:')
        self.db.row_factory = sqlite3.Row
        self.addCleanup(self.db.close)
        migrate(self.db)
        self.db.execute("insert into directory(id,state,name,cricos,sector) values(1,'WA','Test','Unknown','Government')")
        self.db.commit()
        (self.root/'cricos-sites.json').write_text('{"date":"2026-11-02","sites":[]}')
        row = dict(school_id=1,state='WA',year=2026,metric='Median ATAR',value=91,
                   scope='WACE',url='https://school.example.edu.au',source='School',kind='school')
        for year in [2026,2025]:
            bid,_ = stage(self.db,str(year)+'.json',json.dumps([{**row,'year':year}]).encode(),'collector')
            if year==2026:
                for status in ['Approved','Released']:
                    transition(self.db,bid,status,'1','fixture')
        active=SimpleNamespace(mode='production',root=self.root)
        patcher=patch('staging_environment.ACTIVE',active)
        patcher.start()
        self.addCleanup(patcher.stop)

    def start(self,channel='release'):
        self.entry=pack(self.db,self.root,self.path,channel=channel)['entry']
        self.pointer=self.path/'current.json'
        self.pointer.write_text(json.dumps(dict(enabled=True,current=self.entry)))

    def test_no_ledger_fallback_even_if_missing(self):
        self.assertFalse(enabled())
        with self.assertRaises((ValueError,OSError)):
            connect()
        with self.assertRaises(PermissionError):
            connect(True)

    def test_production_guard_preserved_on_cold_read(self):
        from business_write_gate import Gate, MaintenanceError, install_sqlite_guard
        self.start()
        snapshot.verify.cache_clear()
        self.addCleanup(install_sqlite_guard(Gate(self.root/'crm.db', self.root/'gate')))
        self.assertTrue(enabled())
        db = connect()
        self.addCleanup(db.close)
        self.assertEqual(db.execute('pragma query_only').fetchone()[0], 1)
        self.assertEqual(db.execute('pragma trusted_schema').fetchone()[0], 0)
        self.assertEqual([row['year'] for row in views.read(db)], [2026])
        with self.assertRaises(sqlite3.Error):
            db.execute('delete from results')
        with self.assertRaises(PermissionError):
            connect(True)
        with self.assertRaises(MaintenanceError):
            sqlite3.connect(':memory:', factory=sqlite3.Connection)

    def test_verified_display_rows_are_read_only_and_follow_the_pointer(self):
        self.start()
        self.addCleanup(snapshot.verify.cache_clear)
        snapshot.verify.cache_clear()
        with connect() as first:
            rows = views.read(first, display_only=True)
            self.assertEqual(views.read(first), [dict(r) for r in rows])
            with self.assertRaises(TypeError):
                rows[0]["value"] = 0
        with connect() as second:
            self.assertIs(views.read(second, display_only=True), rows)
        self.pointer.write_text(json.dumps(dict(enabled=False, current=self.entry)))
        with self.assertRaises(ValueError):
            connect()
        for status in ("Approved", "Released"):
            transition(self.db, 2, status, "1", "fixture")
        folder = self.root / "next"
        entry = pack(self.db, self.root, folder, channel="release")["entry"]
        name = entry["sha256"] + ".sqlite3"
        (folder / name).rename(self.path / name)
        self.pointer.write_text(json.dumps(dict(enabled=True, current=entry, previous=self.entry)))
        with connect() as updated:
            self.assertEqual([r["year"] for r in views.read(updated, display_only=True)], [2026, 2025])
        (self.path / name).chmod(0o600)
        (self.path / name).write_bytes(b"broken")
        with connect() as fallback:
            self.assertEqual([r["year"] for r in views.read(fallback, display_only=True)], [2026])

    def test_large_picker_escapes_names_and_supports_script_free_selection(self):
        schools = [dict(id=i, state="WA", suburb="Perth", name="</script><b>A & B")
                   for i in range(101)]
        body = views.comparison_picker(schools, {"year": "2026"})
        self.assertNotIn("</script><b>", body)
        self.assertNotIn("<option", body)
        self.assertIn("year=2026&amp;picker=1", body)
        plain = views.comparison_picker(schools, {"picker": "1"})
        self.assertEqual(plain.count("<option"), 101)
        self.assertIn("&lt;/script&gt;&lt;b&gt;A &amp; B", plain)

    def test_reader_only_sees_released_minimal_data(self):
        self.start()
        self.assertTrue(enabled())
        db=connect()
        self.addCleanup(db.close)
        self.assertEqual([row['year'] for row in views.read(db)],[2026])
        self.assertFalse(set(r[1] for r in db.execute('pragma table_info(results)')) & {'raw','actor','batch','verification'})
        for sql in ['delete from results','select * from batches','select * from facts']:
            with self.assertRaises(sqlite3.Error):
                db.execute(sql)
        with self.assertRaises(PermissionError):
            views.read(db,True)

    def test_candidate_cannot_be_relabelled(self):
        self.start('candidate')
        self.assertFalse(enabled())
        self.pointer.write_text(json.dumps(dict(enabled=True,current={**self.entry,'channel':'release'})))
        self.assertFalse(enabled())

    def test_corrupt_disabled_and_previous(self):
        self.start()
        missing={**self.entry,'sha256':'7'*64}
        self.pointer.write_text(json.dumps(dict(enabled=True,current=missing,previous=self.entry)))
        self.assertTrue(enabled())
        self.pointer.write_text(json.dumps(dict(enabled=False,current=self.entry)))
        self.assertFalse(enabled())
        self.pointer.write_text('{')
        self.assertFalse(enabled())
        self.pointer.write_text(json.dumps(dict(enabled=True,current=self.entry)))
        path = self.path/(self.entry['sha256']+'.sqlite3')
        path.chmod(0o600)
        path.write_bytes(b'broken')
        self.assertFalse(enabled())

    def test_admin_cannot_preview_manage_write_or_download(self):
        self.start()
        for method,path,query in [('GET','/manage',{}),('GET','',{'preview':['1']}),
                                   ('GET','',{'export':['csv']}),('POST','',{})]:
            req=SimpleNamespace(parsed=SimpleNamespace(path=views.BASE+path),query=query)
            with self.assertRaises(PermissionError):
                views.request(req,method,True)

    def test_identity_required_on_crm_detail(self):
        self.start()
        self.assertEqual(views.panel(1,{},True,dict(school_name='Other',state='WA')),'')
        self.assertIn('Academic Performance',views.panel(1,{},False,dict(school_name='Test',state='WA')))

    def test_simulation_cannot_be_promoted(self):
        self.db.execute("update events set actor='TEST ONLY' where action='Released'")
        with self.assertRaises(ValueError):
            self.start()


class RetryTest(unittest.TestCase):
    def setUp(self):
        self.start=datetime(2026,12,28,3,tzinfo=MELBOURNE)
        self.url='https://school.example.edu.au/news'
        self.source=self.url+' · 2026'
        self.item=dict(source=self.source,state='WA',status='Blocked')
        self.clean=dict(checks={},attention=[],batches=[],new_rows=0,rejected_rows=0)
        self.bad={**self.clean,'checks':{'Blocked':1},'attention':[self.item]}
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base=Path(self.temp.name).resolve()

    def test_same_week_scope_and_recovery(self):
        cfg=SimpleNamespace(root=self.base/'STAGING_DATA',read_roots=(),nas_write_roots=(),check=lambda p:p)
        root=cfg.root/'rankings'
        root.mkdir(parents=True)
        (root/'ledger.db').touch()
        (root/'weekly-recover.json').write_text(json.dumps(self.clean))
        finish=root/'weekly-finish.json'
        finish.write_text(json.dumps(self.bad))
        with patch.object(runner.s,'ROOT',self.base),patch.object(runner,'offline'),patch.object(runner,'collect') as fetch:
            first=runner.run(cfg,self.start)
            self.assertTrue(first['partial'])
            self.assertFalse(due(first,self.start+timedelta(minutes=59)))
            self.assertIsNone(runner.run(cfg,self.start))
            finish.write_text(json.dumps({**self.clean,'outcomes':[{**self.item,'status':'Checked'}]}))
            recovered=runner.run(cfg,self.start+timedelta(hours=1))
            self.assertEqual(fetch.call_count,4)
            self.assertEqual(fetch.call_args.args[2],'school_pages.py')
            self.assertFalse(recovered['partial'])
            self.assertIsNone(runner.run(cfg,self.start+timedelta(days=2)))

    def test_filters_and_host_cooldown(self):
        key=hashlib.sha256(self.source.encode()).hexdigest()
        with patch.dict(os.environ,RANKING_RETRY_KEYS=json.dumps([key])):
            s=Schedule(self.base,'school',self.start.date())
        self.assertFalse(s.due(self.url+'/other',2026))
        self.assertFalse(s.due(self.url,2025))
        s.observe({'error':'temporary'},'WA',2026,self.url)
        self.assertTrue(s.due(self.url,2026))
        s.observe({'error':'HTTP 403'},'WA',2026,self.url)
        self.assertFalse(s.due(self.url,2026))

    def test_retry_budget_and_next_week(self):
        prior={}
        for n in range(4):
            now=self.start+timedelta(hours=(0,1,7,31)[n])
            r=dict(failed=[],week='2026-12-28',recover=self.clean,finish=self.bad)
            runner.retry_plan(r,prior,now)
            self.assertTrue(r['partial'])
            prior=r
        self.assertTrue(r['needs_review'])
        self.assertFalse(due(r,self.start+timedelta(days=3)))
        self.assertTrue(due(r,self.start+timedelta(days=7)))

    def test_stale_recovery_cleared_by_current_check(self):
        r=dict(failed=[],recover=self.bad,finish={**self.clean,'outcomes':[{**self.item,'status':'Checked'}]})
        runner.retry_plan(r,{},self.start)
        self.assertFalse(r['partial'])

    def test_prior_partial_receipt_and_failed_script(self):
        self.assertTrue(due({'week':'2026-12-28','partial':True},self.start))
        r=dict(failed=[],recover=self.clean,finish=self.bad)
        runner.retry_plan(r,{'retry_keys':{'school_pages.py':[]},'attempt':1},self.start)
        self.assertEqual(r['outstanding'],[self.item])
        self.assertTrue(r['partial'])
        self.assertEqual(r['retry_at'],(self.start+timedelta(hours=6)).isoformat())

    def test_rejections_cannot_be_hidden_by_success(self):
        r=dict(failed=[],recover=self.clean,finish={**self.clean,'rejected_rows':2})
        runner.retry_plan(r,{},self.start)
        self.assertTrue(r['partial'] and r['needs_review'])
        self.assertIsNone(r['retry_at'])

    def test_official_and_matrix_sources_are_separate(self):
        for system,suffix,script in [('official',' · 官方采集','official_fetch.py'),
                                     ('matrix','','public_fetch.py')]:
            result={**self.bad,'attention':[{**self.item,'source':self.url+suffix}]}
            r=dict(failed=[],recover=self.clean,finish=result)
            runner.retry_plan(r,{},self.start)
            self.assertEqual(list(r['retry_keys']),[script])
            with patch.dict(os.environ,RANKING_RETRY_KEYS=json.dumps(r['retry_keys'][script])):
                s=Schedule(self.base,system,self.start.date())
            self.assertTrue(s.due(self.url,2026))
            self.assertFalse(s.due(self.url+'/other',2026))
