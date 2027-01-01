import json
import sqlite3
import unittest

from school_rankings import migrate, stage
from school_rankings.catalog import register
from school_rankings.views import read, school_list, performance, panel


class IndependentDirectory(unittest.TestCase):
    def setUp(self):
        self.c = sqlite3.connect(":memory:")
        self.addCleanup(self.c.close)
        self.c.row_factory = sqlite3.Row
        self.c.execute("pragma foreign_keys=on")
        migrate(self.c)
        self.c.execute("insert into directory(id,name,state) values(1,'Linked','NSW')")
        self.sid = self.add("Independent", "East")
        self.c.commit()
        self.fact = dict(name="Independent", school_id=self.sid, state="VIC", year=2025,
                         metric="rank", value=2, scope="VCE", kind="third_party_rank",
                         source="Test", evidence="1")
        stage(self.c, "test.json", json.dumps([self.fact]).encode(), "test")

    def add(self, name, town, state="VIC"):
        return register(self.c, state, name, town, authority="Test", evidence="1")

    def test_namespace_and_replay(self):
        self.c.execute("begin")
        self.assertLess(self.sid, 0)
        self.assertEqual(self.sid, self.add("Independent", "East"))
        self.assertNotEqual(self.sid, self.add("Independent", "West"))
        self.assertNotEqual(self.sid, self.add("Independent", "East", "TAS"))
        with self.assertRaises(ValueError):
            self.add("Linked", "", "NSW")
        with self.assertRaises(ValueError):
            self.add("Independent", "")
        self.c.rollback()
        self.assertEqual(self.c.execute("select count(*) from directory").fetchone()[0], 2)

    def test_pending_visibility(self):
        public = read(self.c)
        self.assertNotIn("Independent · East", school_list(self.c, {}, public))
        self.assertNotIn(f'value="{self.sid}"', school_list(self.c, {}, public))
        with self.assertRaises(ValueError):
            performance(self.c, {}, [self.sid], public)
        self.assertEqual(panel(self.sid, {}, True), "")

    def test_links_filter_and_export(self):
        rows = read(self.c, True)
        q = {"directory":"独立目录", "preview":"1"}
        body = school_list(self.c, q, rows, True)
        self.assertNotIn("/schools/-", body)
        self.assertIn("/school-rankings/compare?", body)
        self.assertIn("/schools/1?", school_list(self.c, {"directory":"CRM"}, rows))
        self.assertIn('action="/school-rankings/compare#', performance(self.c, q, [self.sid], rows))
        self.assertIn("/schools/1?", body)
        self.assertNotIn("独立目录", body)
        compare = performance(self.c, q, [1,self.sid], rows)
        self.assertIn("Independent · East", compare)
        self.assertNotIn("独立目录", compare)
        export = school_list(self.c, dict(q, export="csv"), rows)
        self.assertEqual(len(export), 2)
        self.assertEqual(export[1][3], "Unknown")
        self.assertEqual(len(school_list(self.c, dict(q, export="csv", international="0"), rows)), 1)

    def test_held_ratio_replay_after_registration(self):
        from school_rankings.bridge import accept
        from tests.test_school_rankings_annual import fixture
        data = fixture(name="Standalone", success="22")
        self.assertTrue(accept(self.c, "NSW", 2026, data))
        with self.c:
            self.c.execute("begin")
            self.add("Standalone", "", "NSW")
        self.assertEqual(accept(self.c, "NSW", 2026, data), [])
        self.assertTrue(accept(self.c, "NSW", 2026, fixture(name="Standalone", success="25")))

