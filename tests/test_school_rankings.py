import csv
import io
import json
import sqlite3
import unittest
from datetime import date
from types import SimpleNamespace
from unittest.mock import patch

from school_rankings import split_valid,reprocess,migrate,parse,stage,transition,match,UNITS
from school_rankings.intake import next_due,check
from school_rankings.views import read,performance,school_list,chart,request,delta


class Rankings(unittest.TestCase):
    def setUp(self):
        self.c=c=sqlite3.connect(":memory:")
        self.addCleanup(c.close)
        c.row_factory=sqlite3.Row
        c.execute("pragma foreign_keys=on")
        migrate(c)
        for i,state in enumerate(("VIC","NSW","VIC","QLD","SA","WA","ACT","NT","TAS"),1):
            c.execute("insert into directory values(?,?,?,?,?,?,?,?,?,?,?,?)",
                (i,"College "+str(i),state,"Catholic","City","Bay","Park","3000",1,"Unknown",str(i+100),"7-12"))
        c.commit()
        self.r=dict(acara="101",state="VIC",year=2025,scope="VCE",metric="rank",value=9,source="BE",
                    kind="third_party_rank",url="https://example.org",total=100)

    def add(self,**opts):
        return stage(self.c,"test.json",json.dumps([{**self.r,**opts}]).encode(),"test")[0]

    def change(self,bid,action):
        transition(self.c,bid,action,"tester","review")

    def release(self,**opts):
        bid=self.add(**opts)
        self.change(bid,"Approved")
        self.change(bid,"Released")
        return bid

    def test_migration(self):
        migrate(self.c)
        self.assertEqual(self.c.execute("select count(*) from directory").fetchone()[0],9)
        self.assertEqual(self.c.execute("pragma foreign_key_check").fetchall(),[])

    def test_approval_revert(self):
        first=self.release()
        second=self.add(value=3)
        self.assertEqual(read(self.c)[0]["value"],9)
        self.assertRaises(ValueError,self.change,second,"Released")
        self.change(second,"Approved")
        self.change(second,"Released")
        self.assertEqual(read(self.c)[0]["value"],3)
        self.assertEqual(read(self.c)[0]["version"],2)
        self.assertRaises(ValueError,self.change,first,"Reverted")
        self.change(second,"Reverted")
        self.assertEqual(read(self.c)[0]["value"],9)
        self.assertEqual(self.c.execute("select count(*) from facts").fetchone()[0],2)

    def test_reject(self):
        b=self.add()
        self.change(b,"Rejected")
        self.assertFalse(read(self.c,True))
        self.change(b,"Pending")
        self.assertEqual(len(read(self.c,True)),1)
        self.assertFalse(read(self.c))

    def test_stale(self):
        a=self.add()
        self.release(value=4)
        self.assertRaises(ValueError,self.change,a,"Approved")

    def test_conflict(self):
        self.release()
        bid=self.add(source="Different",value=3)
        self.assertRaises(ValueError,self.change,bid,"Approved")
        self.assertEqual(self.c.execute("select issue from facts where batch=?",(bid,)).fetchone()[0],"来源冲突")

    def test_repeat(self):
        self.assertEqual(self.add(),self.add())
        self.assertEqual(len(read(self.c,True)),1)

    def test_dry(self):
        data=json.dumps([self.r]).encode()
        report=stage(self.c,"x.json",data,"test",True)[1]
        self.assertEqual(report[0][-1],"新增")
        self.assertEqual(self.c.execute("select count(*) from batches").fetchone()[0],0)

    def test_identity(self):
        self.assertEqual(match(self.c,self.r),1)
        for k,v in [("state","NSW"),("school_id","2"),("name","Campus 2"),("acara","999")]:
            self.assertIsNone(match(self.c,{**self.r,k:v}))

    def test_bad_data(self):
        for v in [0,-1,101,"PNO","I/D","",1.5,"NaN"]:
            self.assertRaises(ValueError,self.change,self.add(value=v),"Approved")
        self.assertFalse(read(self.c,True))

    def test_query(self):
        self.release()
        self.release(year=2024,value=12)
        self.release(metric="Median Study Score",value=31)
        rows=read(self.c)
        q=dict(export="csv",year="2025",q="College 1",area="Bay",state="VIC",sector="Catholic",
               international="1",cricos="Unknown",lo="1",hi="9",source="BE",scope="VCE",metric="Median Study Score",edition="complete")
        result=school_list(self.c,q,rows)
        self.assertEqual(len(result),2)
        self.assertIn("↑ 3",result[1])
        for k in set(q)-{"export"}:
            with self.subTest(k=k):
                self.assertEqual(len(school_list(self.c,{**q,k:"2026" if k in ("year","lo") else "2" if k=="hi" else "other"},rows)),1)
        self.assertIn("Not Published",school_list(self.c,{},rows))

    def test_compare(self):
        self.release(year=2024)
        self.release(year=2026,value=3)
        self.release(year=2025,scope="other",value=4)
        rows=read(self.c)
        body=performance(self.c,{},[1,2,3,4,5],rows)
        self.assertEqual(body.count("<circle"),3)
        self.assertNotIn('stroke-width="2.4"',body)
        self.assertEqual(delta(rows[0],rows[1]),"—")
        self.assertRaises(ValueError,performance,self.c,{},list(range(1,7)),rows)

    def test_formats(self):
        from openpyxl import Workbook
        w=Workbook()
        w.active.append(list(self.r))
        w.active.append(list(self.r.values()))
        out=io.BytesIO()
        w.save(out)
        self.assertEqual(parse("x.xlsx",out.getvalue())[0]["value"],"9")
        self.assertEqual(parse("x.csv",b"school_id,value\n1,9")[0]["value"],"9")

    def test_permissions(self):
        for path,q in [("/school-rankings/manage",{}),("/school-rankings",{"preview":["1"]})]:
            h=SimpleNamespace(parsed=SimpleNamespace(path=path),query=q)
            for method in ("POST","GET"):
                self.assertRaises(PermissionError,request,h,method,False)

    def test_schedule(self):
        self.assertEqual(next_due(date(2026,12,31)),date(2027,1,1))
        self.assertEqual(next_due(date(2026,6,1)),date(2026,6,8))
        self.assertEqual(next_due(date(2026,10,31)),date(2026,11,1))
        from tempfile import TemporaryDirectory
        from pathlib import Path
        with TemporaryDirectory() as tmp:
            root=Path(tmp)/"rankings"
            with patch("school_rankings.intake.ROOT",root), patch("school_rankings.bridge.ROOT",root), patch("school_rankings.feeds.ROOT",root):
                check(self.c)
                check(self.c)
                self.assertEqual(self.c.execute("select count(*) from batches").fetchone()[0],0)
        self.assertEqual(self.c.execute("select count(*) from runs").fetchone()[0],8)

    def test_split(self):
        data=json.dumps([self.r,{**self.r,"value":"PNO","acara":"103"}]).encode()
        old=stage(self.c,"test.json",data,"test")[0]
        new=split_valid(self.c,old,"test","hold PNO")
        self.change(new,"Approved")
        self.change(new,"Released")
        self.assertEqual(len(read(self.c)),1)
        self.assertEqual(self.c.execute("select count(*) from facts where batch=?",(old,)).fetchone()[0],2)

    def test_retry(self):
        old=self.add()
        self.change(old,"Rejected")
        new=reprocess(self.c,old,"test","check")
        self.assertNotEqual(old,new)
        self.assertEqual(len(read(self.c,True)),1)

    def test_repeated_values(self):
        self.release()
        self.assertIsNone(self.add(retrieved="2026-01-22"))
        self.assertEqual(self.c.execute("select count(*) from facts").fetchone()[0],1)

    def test_archive(self):
        from school_rankings import install,archive
        from pathlib import Path
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp)/"ledger.db"
            with patch("school_rankings.ROOT",p.parent),patch("school_rankings.location",return_value=p):
                install()
                saved=archive()
                self.assertFalse(p.exists())
                saved.rename(p)
                with sqlite3.connect(p) as db:
                    self.assertEqual(db.execute("pragma user_version").fetchone()[0],1)

    def test_adapters(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from school_rankings.adapters import normalize
        with TemporaryDirectory() as tmp,patch("school_rankings.adapters.ROOT",Path(tmp)):
            n=dict(year=2025,source="https://www.nsw.gov.au/test/2025",aggregation="main_school_name.keyword",
                   metric="NSW HSC Distinguished Achievers entries",rows=[dict(name="College 2",entries=6)])
            p=Path("NESA-2025.json")
            _,data=normalize(self.c,"NSW",p,json.dumps(n).encode())
            self.assertEqual(json.loads(data)[0]["value"],6)
            n["year"]=2026
            self.assertRaises(ValueError,normalize,self.c,"NSW",p,json.dumps(n).encode())
            sample=b"<table><tr><th>School</th><th>Year</th><th>Rank</th></tr><tr><td>College 1</td><td>2025</td><td>3</td></tr></table>"
            _,data=normalize(self.c,"VIC",Path("BetterEducation-1.html"),sample)
            self.assertEqual(json.loads(data)[0]["value"],"3")

    def test_licensed_annual_feed(self):
        from school_rankings import feeds
        from tempfile import TemporaryDirectory
        from pathlib import Path
        with TemporaryDirectory() as tmp,patch.object(feeds,"ROOT",Path(tmp)),patch("school_rankings.adapters.ROOT",Path(tmp)):
            config=dict(state="VIC",permission_reference="test",enabled=True,url="https://example.edu.au/{year}.json",
                        filename="results.json",name="test")
            (Path(tmp)/"authorized-feeds.json").write_text(json.dumps([config]))
            def payload(url):
                return json.dumps([{**self.r,"year":int(url[-9:-5])}]).encode()
            with patch.object(feeds,"fetch",side_effect=payload) as get:
                feeds.poll(self.c,next_due(date.today()))
                n=get.call_count
                self.assertGreater(n,0)
                feeds.poll(self.c,next_due(date.today()))
                self.assertEqual(get.call_count,n)
                self.assertEqual(len(read(self.c,True)),n)
                self.assertFalse(read(self.c))
            with patch.object(feeds,"fetch",side_effect=ValueError("denied")):
                feeds.poll(self.c,next_due(date.today()),True)
                self.assertEqual(self.c.execute("select count(*) from runs where status='Failed'").fetchone()[0],n)

    def test_exact_duplicate_dry_report(self):
        self.add()
        report=stage(self.c,"test.json",json.dumps([self.r]).encode(),"test",True)[1]
        self.assertEqual(report[0][-1],"批次已存在")
        self.assertEqual(report[0][8],9)

    def test_off(self):
        from school_rankings.views import panel
        with patch("school_rankings.views.enabled",return_value=False),patch("school_rankings.views.connect") as open_db:
            self.assertEqual(panel(1,{},True),"")
            open_db.assert_not_called()

