"""Offline source tests using synthetic tables, without downloading or changing CRM data."""
import unittest
import sqlite3
import json
from unittest.mock import patch
from school_rankings import migrate
from school_rankings.bridge import accept
from school_rankings.matrix import extract
from school_rankings.views import read,pick


def fixture(year=2026,rank="4",success="25",note="",name="Alpha School *"):
    header=f"<tr><th>School</th><th>{year}</th><th>prev</th><th>prev2</th><th>Success rate (%)</th><th>students</th><th>entries</th><th>high</th></tr>"
    def line(n,r):
        return f"<tr><td>{n}</td><td>{r}</td><td>34</td><td>12</td><td>{success}</td><td>20</td><td>100</td><td>25</td></tr>"
    return ("<html>"+note+"<table>"+header+line(name,rank)+"".join(line("Undisclosed",i) for i in range(149))+"</table></html>").encode()


class Annual(unittest.TestCase):
    def setUp(self):
        self.c=sqlite3.connect(":memory:")
        self.c.row_factory=sqlite3.Row
        self.addCleanup(self.c.close)
        migrate(self.c)
        with self.c:
            self.c.execute("insert into directory(id,name,state,acara) values(1,'Alpha School','NSW','3001')")

    def test_annual_scope_and_graduating_cohort(self):
        rows=list(extract(self.c,"NSW",2026,fixture()))
        self.assertEqual([r["school_id"] for r in rows],[1,1])
        self.assertEqual(rows[1]["value"],4)
        self.assertIn("IB",rows[0]["note"])
        self.assertEqual(rows[0]["metric"],"HSC Success Rate")
        self.assertNotIn("total",rows[1])

    def test_fail_closed(self):
        for page in (fixture(year=2025),fixture().replace(b"Success rate",b"New format"),b"<table></table>"):
            with self.assertRaises(ValueError):
                list(extract(self.c,"NSW",2026,page))

    def test_ratio_mismatch(self):
        accept(self.c,"NSW",2026,fixture(success="22"))
        self.assertFalse(read(self.c,True))
        self.assertEqual(self.c.execute("select count(*) from facts where issue!=''").fetchone()[0],2)

    def test_missing_rank(self):
        accept(self.c,"NSW",2026,fixture(rank="–"))
        self.assertEqual([x["metric"] for x in read(self.c,True)],["HSC Success Rate"])

    def test_non_substantive_change(self):
        accept(self.c,"NSW",2026,fixture())
        self.assertEqual(accept(self.c,"NSW",2026,fixture(note="new style")),[])
        self.assertEqual(self.c.execute("select count(*) from facts").fetchone()[0],2)

    def test_material_change_keeps_history(self):
        accept(self.c,"NSW",2026,fixture())
        accept(self.c,"NSW",2026,fixture(rank="7"))
        self.assertEqual(self.c.execute("select count(*) from facts").fetchone()[0],3)
        self.assertFalse(read(self.c))
        self.assertEqual(pick(read(self.c,True),2026)["value"],7)

    def test_distinct_scopes(self):
        accept(self.c,"NSW",2026,fixture())
        matrix=pick(read(self.c,True),2026)
        existing=dict(matrix,source="Better Education",value=6)
        from school_rankings.views import delta
        self.assertEqual(delta(matrix,existing),"—")

    def test_same_name_held(self):
        with self.c:
            self.c.execute("insert into directory(id,name,state) values(2,'Alpha School','NSW')")
        accept(self.c,"NSW",2026,fixture())
        self.assertFalse(read(self.c,True))

