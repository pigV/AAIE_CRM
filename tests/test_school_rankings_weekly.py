import json
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from school_rankings import migrate, stage, transition
from school_rankings.weekly import import_delta, due, slot, MELBOURNE
from school_rankings.readiness import inspect
from school_rankings.views import read
from tools import school_ranking_weekly as runner


class Weekly(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.base = Path(t.name).resolve()
        self.root = self.base / "STAGING_DATA" / "rankings"
        self.root.mkdir(parents=True)
        self.file = self.root / "ledger.db"
        self.db = sqlite3.connect(self.file)
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        migrate(self.db)
        self.db.execute("insert into directory(id,name,state) values(1,'School','WA')")
        self.db.commit()
        self.row = dict(school_id=1,state="WA",metric="Median ATAR",year=2026,scope="WACE",
                        value=90,kind="school",url="https://school.example.edu.au",source="School")
        self.cfg = SimpleNamespace(root=self.root.parent, read_roots=(), nas_write_roots=(), check=lambda p:p)

    def add(self,c,**opts):
        return stage(c,"test.json",json.dumps([{**self.row,**opts}]).encode(),"test")[0]

    def test_melbourne_dst_and_catchup(self):
        for month,day,hour in [(1,5,16),(7,6,17)]:
            monday = datetime(2026,month,day,3,tzinfo=MELBOURNE)
            self.assertEqual(monday.astimezone(timezone.utc).hour,hour)
            self.assertEqual(slot(monday),monday.date())
            self.assertFalse(due(None,monday.replace(hour=2)))
            self.assertTrue(due(None,monday))
            last = {"week":monday.date().isoformat()}
            self.assertFalse(due(last,monday.replace(day=day+7,hour=2)))
            self.assertTrue(due(last,monday.replace(day=day+9)))

    def test_staging_only(self):
        self.cfg.read_roots = ("forbidden",)
        with self.assertRaises(RuntimeError):
            runner.run(self.cfg,datetime.now(MELBOURNE))

    def test_week_once_failure_retry_and_lock(self):
        import fcntl, subprocess
        when = datetime(2026,12,28,3,tzinfo=MELBOURNE)
        for phase in ["finish","recover"]:
            (self.root/("weekly-"+phase+".json")).write_text('{"checks":{},"batches":[],"new_rows":0,"rejected_rows":0,"attention":[]}')
        with patch.object(runner.s,"ROOT",self.base), patch.object(runner,"offline"), patch.object(runner,"collect") as get:
            get.side_effect=subprocess.TimeoutExpired("collector",10)
            with self.assertRaises(RuntimeError):
                runner.run(self.cfg,when)
            self.assertFalse((self.root/"weekly-last.json").exists())
            get.side_effect=None
            with (self.root/"update.lock").open("a") as lock:
                fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
                with self.assertRaises(BlockingIOError):
                    runner.run(self.cfg,when)
            self.assertEqual(runner.run(self.cfg,when)["new_rows"],0)
            self.assertIsNone(runner.run(self.cfg,when))
            self.assertEqual(get.call_count,6)

    def test_backup_pending_and_byte_identical_replay(self):
        outcome = import_delta(self.db,self.root,self.add)
        self.assertEqual(len(outcome["batches"]),1)
        self.assertFalse(read(self.db))
        self.assertEqual(len(read(self.db,True)),1)
        with sqlite3.connect(self.root/"weekly-backups"/outcome["backup"]) as old:
            self.assertEqual(old.execute("select count(*) from facts").fetchone()[0],0)
        before = self.file.read_bytes()
        def repeat(c):
            self.add(c)
            self.add(c,retrieved="2026-12-30")
            c.execute("insert into runs(status) values('Blocked')")
            c.commit()
        again = import_delta(self.db,self.root,repeat)
        self.assertEqual(again["checks"],{"Blocked":1})
        self.assertEqual(again["batches"],[])
        self.assertEqual(before,self.file.read_bytes())

    def test_provisional_blocked(self):
        b = self.add(self.db,edition="provisional")
        with self.assertRaisesRegex(ValueError,"临时"):
            transition(self.db,b,"Approved","admin","test")
        self.assertEqual(len(inspect(self.db)[1]),1)

    def test_older_conflicting_pending_is_blocked(self):
        b = self.add(self.db)
        newer = self.add(self.db,value=91)
        with self.assertRaisesRegex(ValueError,"冲突"):
            transition(self.db,b,"Approved","admin","test")
        self.assertFalse(read(self.db))
        preview, held = inspect(self.db)
        self.assertEqual([r["batch"] for r in preview],[newer])
        self.assertIn("冲突",held[1])
        self.assertNotIn(2,held)
        transition(self.db,newer,"Approved","admin","reviewed correction")
        self.assertFalse(read(self.db))

    def test_mixed_batch_must_not_leak(self):
        data = json.dumps([self.row,dict(self.row,metric="Highest ATAR",edition="provisional")]).encode()
        bid,_ = stage(self.db,"mixed.json",data,"test")
        _,held = inspect(self.db)
        self.assertEqual(held,{1:"同批存在待核项",2:"临时数据"})
        with self.assertRaises(ValueError):
            transition(self.db,bid,"Approved","admin","review")
        self.assertEqual(read(self.db),[])

    def test_trend_exact_rank_and_year_only(self):
        from school_rankings.trend import trends
        raw = "<table><tr><th>School Name</th><th>Year</th><th>Rank</th><th>State Overall Score</th></tr><tr><td>Test</td><td>2025</td><td>3</td><td>99</td></tr></table>"
        self.assertEqual(list(trends(raw,2024)),[])
        self.assertEqual(list(trends(raw,2025))[0]["bettereducation_rank"],"3")
        self.assertFalse(list(trends(raw.replace(">Rank<",">Legacy Rank<"),2025)))

    def test_failed_extraction_has_no_side_effects(self):
        def fail(c):
            self.add(c)
            raise ValueError("bad input")
        before = self.file.read_bytes()
        with self.assertRaises(ValueError):
            import_delta(self.db,self.root,fail)
        self.assertEqual(before,self.file.read_bytes())

    def test_local_intake_all_states_and_second_week_noop(self):
        from contextlib import ExitStack
        from school_rankings import adapters, intake, bridge, feeds, weekly, STATES
        folder = self.root / "inbox" / "WA"
        folder.mkdir(parents=True)
        (folder/"source.json").write_text(json.dumps([self.row]))
        def connection(write=False):
            db=sqlite3.connect(self.file)
            db.row_factory=sqlite3.Row
            return db
        def dispatch(cfg,phase):
            if phase=="prepare":
                weekly.prepare()
            else:
                weekly.consume(phase=="recover")
        first = datetime(2026,12,28,3,tzinfo=MELBOURNE)
        later = datetime(2027,1,4,3,tzinfo=MELBOURNE)
        with ExitStack() as stack:
            for module in (adapters,intake,bridge,feeds,weekly):
                stack.enter_context(patch.object(module,"ROOT",self.root))
            stack.enter_context(patch.object(weekly,"connect",connection))
            stack.enter_context(patch.object(runner.s,"ROOT",self.base))
            stack.enter_context(patch.object(runner,"offline",dispatch))
            network=stack.enter_context(patch.object(runner,"collect"))
            summary=runner.run(self.cfg,first)
            self.assertEqual(summary["new_rows"],1)
            self.assertEqual(summary["finish"]["checks"],{"Checked":1,"Pending":len(STATES)-1})
            self.assertEqual(len(summary["finish"]["attention"]),len(STATES)-1)
            self.assertFalse(read(self.db))
            self.assertIsNone(runner.run(self.cfg,first))
            before=self.file.read_bytes()
            report=runner.run(self.cfg,later)
            self.assertEqual(report["batches"],[])
            self.assertEqual(report["new_rows"],0)
            self.assertEqual(before,self.file.read_bytes())
            self.assertEqual(network.call_count,6)
