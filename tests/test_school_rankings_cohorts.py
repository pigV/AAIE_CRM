import json
import sqlite3
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

from school_rankings.school_import import extract
from school_rankings.school_pages import prioritize, targets
from school_rankings.increment import priorities
from school_rankings.cohorts import upgraded


class ReleaseTest(unittest.TestCase):
    def test_school_and_year(self):
        page = b"<title>Class of 2026 Results - St Mark's Anglican Community School</title>2026 academic results median ATAR of 81.55 , with one of our students achieving our highest score of 97.5 . 90.0 and above (top 10% of all students in WA) 25.68% notional ATAR of 70"
        self.assertEqual(extract("stmarks_wa",2026,page),
                         {"Median ATAR":81.55,"Highest ATAR":97.5,"ATAR ≥90%":25.68})
        self.assertFalse(extract("stmarks_wa",2027,page))
        self.assertFalse(extract("stmarks_wa",2026,page.replace(b"Mark",b"Test")))
        with self.assertRaises(ValueError):
            extract("stmarks_wa",2026,page.replace(b"97.5",b"74.2"))

    def test_school_scope(self):
        page = b"<title>2026 Prince Alfred College</title>overall results can be summarised as follows: 6.3% of students received an ATAR of 99+ 28% of students received an ATAR of 95+ 46.9% of students received an ATAR of 90+ Overall Median ATAR 89.25"
        self.assertEqual(extract("pac_adelaide",2026,page)["Median ATAR"],89.25)
        with self.assertRaises(ValueError):
            extract("pac_adelaide",2026,page.replace(b"28%", b"70%"))

    def test_holds_and_replay(self):
        from contextlib import closing
        with closing(sqlite3.connect(":memory:")) as db:
            db.executescript("""create table batches(id,status);insert into batches values(5,'Pending');
                create table facts(id,batch,school,year text,metric,scope,source,issue,edition,url);
                insert into facts values(1,5,7,'2026','Median ATAR','SACE','School','', 'provisional','url');
                create table visible(id); create table events(batch,action);""")
            row=dict(school_id=7,year="2026",scope="SACE",metric="Median ATAR",source="School",url="url")
            self.assertTrue(upgraded(db,row,"hamilton"))
            self.assertFalse(upgraded(db,dict(row,url="another"),"hamilton"))
            db.execute("insert into events values(5,'保留待确认')")
            self.assertFalse(upgraded(db,row,"hamilton"))
            db.execute("delete from events")
            db.execute("update facts set edition='complete'")
            self.assertFalse(upgraded(db,row,"hamilton"))

    def test_priority_is_order_only(self):
        today=date(2027,1,8)
        with tempfile.TemporaryDirectory() as folder:
            p=Path(folder).resolve()
            plan=list(targets(today,True))
            hint=p/"school-priority.json"
            hint.write_text(json.dumps({"year":2026,"keys":{"stmarks_wa":0,"bad":0}}))
            result=list(prioritize(p,today,plan))
            self.assertEqual(result[0][:2],("stmarks_wa",2026))
            self.assertCountEqual(plan,result)
            self.assertEqual(list(prioritize(p,date(2027,4,1),plan)),plan)
            hint.write_text("{")
            self.assertEqual(list(prioritize(p,today,plan)),plan)

    def test_verified_academic(self):
        verified={k:("已核对",[]) for k in (1051,981,1017)}
        rows=[dict(school=k,year=2026,metric=m,edition=e) for k,m,e in
              [(1051,"rank","complete"),(981,"Median ATAR","provisional"),(1017,"Highest ATAR","complete")]]
        with patch("school_rankings.registration.registry",return_value=("2026-11-02",verified)):
            from unittest.mock import MagicMock
            stats,plan=priorities(MagicMock(),rows,Path("."),date(2026,12,22))
        self.assertEqual((stats["missing"],stats["provisional_only"]),(1,1))
        self.assertEqual(plan["keys"]["stmarks_wa"],0)
        self.assertEqual(plan["keys"]["sthildas_qld"],1)
        self.assertNotIn("pac_adelaide",plan["keys"])
