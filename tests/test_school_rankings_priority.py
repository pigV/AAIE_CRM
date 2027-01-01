"""Priority audit, latest score, per-source scheduling and coverage regression."""
from datetime import date
from hashlib import sha256
from pathlib import Path
import json
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from school_rankings import migrate, official_fetch, school_pages
from school_rankings.cadence import Schedule, next_check, conditional, reported_due
from school_rankings.registration import match_sites
from school_rankings.review import gaps
from school_rankings.views import school_list, read
from school_rankings.increment import checkpoint, summarize
from tools.school_ranking_cycle import monthly_due


class RankingPriority(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.today = date(2026,12,21)
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        migrate(self.db)
        self.db.execute("insert into directory values(1,'Example College','WA','Private','','','Perth','6000',1,'Unknown','','12')")
        self.school = self.db.execute("select * from directory").fetchone()
        self.site = dict(site="Example College Ltd",provider="00123X",state="WA",city="Perth",
                         postcode="6000",course="11111A",expired="No",rows=[4,5,6,7])
        self.db.execute("insert into batches(id,status,digest) values(1,'Pending','test')")
        self.db.execute("insert into sources values('School','school')")
        self.db.execute("insert into sources values('Other','third_party_results')")
        self.url = "https://example.invalid/a"

    def add(self, year, metric="Median ATAR", source="School", value=85):
        self.db.execute("""insert into facts(batch,school,year,state,metric,unit,scope,source,url,
          retrieved,value,edition) values(1,1,?,'WA',?,'分','WACE',?,?,'2026-12-18',?,'complete')""",
          (year,metric,source,self.url,value))

    def listing(self, **kwargs):
        return school_list(self.db,dict(dict(export="csv",year="2026",mode="latest"),**kwargs),read(self.db,True))

    def test_site_requires_locality_and_active_course(self):
        def status(*sites):
            return match_sites([self.school],sites)[1][0]
        self.assertEqual(status(self.site),"已核对")
        for k,v in [("state","SA"),("expired","Yes"),("city","Other"),("postcode","6001"),("course","")]:
            self.assertNotEqual(status(dict(self.site,**{k:v})),"已核对")
        self.assertEqual(status(self.site,dict(self.site,provider="ABC")),"待核校区")

    def test_exclusions_are_institution_specific(self):
        for name,want in [("University High School",True),("Sir Joseph Banks High School",True),
                          ("St Joseph’s College",False),("Example University",False),
                          ("TAFE Campus",False),("Community Education Centre",False)]:
            item=dict(self.school,name=name)
            outcome=match_sites([item],[dict(self.site,site=name)])[1][0]
            self.assertEqual(outcome=="已核对",want,name)

    def test_priority_and_background(self):
        (self.root/"cricos-sites.json").write_text(json.dumps(dict(date="2026-11-02",sites=[self.site])))
        self.add(2026,"Cohort")
        record = gaps(self.db,read(self.db,True),2026,self.root)[1]
        self.assertEqual((record[0],record[6],record[10]),(0,"00123X","缺学术成绩"))
        self.add(2025)
        self.assertEqual(gaps(self.db,read(self.db,True),2026,self.root)[1][10],"仅有往届成绩")

    def test_latest_never_carries_rank_or_background(self):
        self.add(2025,"rank")
        self.add(2025)
        self.add(2026,"WACE awards")
        row = self.listing()[1]
        self.assertEqual(row[5],"Not Published")
        self.assertEqual(row[15:17],["2026","2025"])
        self.assertIn("往届",row[17])
        self.assertEqual(row[18],self.url)
        self.assertEqual(len(self.listing(mode="",metric="Median ATAR")),1)
        self.assertEqual(len(self.listing(year="2024",metric="Median ATAR")),1)
        self.assertFalse(read(self.db,False))

    def test_latest_respects_scope_source_and_metric(self):
        self.add(2025)
        self.add(2026,"Highest ATAR","Other",99)
        self.assertEqual(self.listing()[1][16],"2026")
        self.assertEqual(self.listing(source="School")[1][16],"2025")
        self.assertEqual(self.listing(metric="Median ATAR")[1][16],"2025")
        self.assertEqual(len(self.listing(scope="QCE")),1)

    def test_new_coverage_deduplicated(self):
        before=checkpoint(self.db)
        self.add(2025)
        self.add(2025,"Highest ATAR")
        self.add(2026,"Cohort")
        result=summarize(self.db,before,self.root,self.today)
        self.assertEqual(result["years"]["all"],dict(new_academic=2,first_schools=1,first_crm=1,crm_missing=0))
        self.assertEqual(result["years"]["2026"]["crm_missing"],1)
        before=checkpoint(self.db)
        self.add(2025,value=89)
        self.assertEqual(summarize(self.db,before,self.root,self.today)["years"]["all"]["first_crm"],0)
        self.assertEqual(summarize(self.db,checkpoint(self.db),self.root,self.today)["new_rows"],0)

    def test_cadence(self):
        def due(state,year,repeats=0):
            return next_check(self.today,state,year,repeats)
        self.assertEqual(due("WA",2026,7),date(2026,12,22))
        self.assertEqual(due("ACT",2026),date(2026,12,24))
        self.assertEqual(due("SA",2026,4),date(2027,1,4))
        self.assertEqual(due("WA",2024),date(2027,1,1))
        self.assertEqual(next_check(date(2027,1,1),"WA",2026),date(2027,1,2))
        stamp=self.root/"date"
        stamp.write_text("2026-12-01")
        self.assertFalse(monthly_due(stamp,self.today))
        self.assertTrue(monthly_due(stamp,date(2027,1,1)))
        self.assertEqual(reported_due({"next_check":"bad"},self.today),"2026-12-21")

    def test_not_modified_needs_verified_blob(self):
        plan=Schedule(self.root,"one",self.today)
        digest=sha256(b"x").hexdigest()
        (self.root/digest).write_bytes(b"x")
        plan.fetch(self.url,lambda url,v:(b"x",{"etag":"V1"}))
        plan.observe(dict(sha256=digest),"WA",2026,self.url)
        plan.save()
        repeat=Schedule(self.root,"one",date(2026,12,22))
        self.assertTrue(repeat.due(self.url,2026))
        self.assertEqual(repeat.fetch(self.url,lambda url,v:(None,v) if v["etag"]=="V1" else (b"",{})),b"x")
        item=dict(sha256=digest)
        repeat.observe(item,"WA",2026,self.url)
        self.assertTrue(item["not_modified"])
        (self.root/digest).write_bytes(b"y")
        with self.assertRaises(ValueError):
            repeat.fetch(self.url,lambda url,v:(None,{}))

    def test_conditional_request(self):
        with patch("school_rankings.cadence.subprocess.run") as run:
            run.return_value.stdout=b"HTTP/2 304\r\n\r\n"
            self.assertIsNone(conditional(self.url,{"etag":"ok"})[0])
            self.assertIn("If-None-Match: ok",run.call_args.args[0])
            with self.assertRaises(ValueError):
                conditional(self.url,{"etag":"bad\r\nX: bad"})

    def test_blocked_host_respected_even_on_force(self):
        calls=[]
        def deny(url):
            calls.append(url)
            raise ValueError("HTTP 403")
        plan=Schedule(self.root,"official",self.today)
        receipt=official_fetch.collect(self.root,[],deny,schedule=plan)
        self.assertEqual(len(receipt),2)
        self.assertTrue(all(r["next_check"]=="2026-12-28" for r in receipt))
        plan.save()
        repeat=Schedule(self.root,"official",self.today,True)
        self.assertFalse(official_fetch.collect(self.root,[],deny,schedule=repeat))
        self.assertEqual(len(calls),2)

    def test_shared_school_page_requested_once_then_skipped(self):
        key=next(iter(school_pages.SITES))
        plan=Schedule(self.root,"school",self.today)
        with patch.object(school_pages,"targets",return_value=[(key,y,self.url) for y in (2025,2026)]), \
                patch.object(school_pages.time,"sleep"),patch.object(plan,"fetch",return_value=b"page") as fetch:
            for _ in range(2):
                school_pages.collect(self.root,lambda _:b"User-agent: *\nAllow: /",schedule=plan)
            self.assertEqual(fetch.call_count,1)
            self.assertEqual(plan.skipped,2)
