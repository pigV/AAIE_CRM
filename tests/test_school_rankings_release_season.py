import fcntl
from datetime import date
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from lxml import html

from school_rankings.brisbane import metrics
from school_rankings.cadence import Schedule
from school_rankings.school_import import extract
from tools import school_ranking_cycle as cycle


class ReleaseSeasonTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        (self.root / "rankings").mkdir()

    def test_active_cohort_daily_and_rate_limit_respected(self):
        for state in ("QLD", "SA", "WA"):
            plan = Schedule(self.root, "school", date(2027, 1, 2))
            url = "https://school.example.edu.au/results"
            for _ in range(6):
                item = {"sha256": "a" * 64}
                plan.observe(item, state, 2026, url)
                self.assertEqual(item["next_check"], "2027-01-03")
            plan.observe({"error": "HTTP 429"}, state, 2026, url)
            plan.save()
            later = Schedule(self.root, "school", date(2027, 1, 3), force=True)
            self.assertFalse(later.due(url, 2026))
            self.assertFalse(later.due(url + "/new", 2026))

    def test_idle_watcher_releases_ledger_lock(self):
        class Local:
            root = self.root
            check = staticmethod(lambda path: path)
        (self.root / "rankings/next-check.txt").write_text("2099-01-01")
        cycle.run_once(Local())
        with (self.root / "rankings/update.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaises(BlockingIOError):
                cycle.run_once(Local())

    def test_history_can_run_before_normal_due_date(self):
        class Local:
            root = self.root
            check = staticmethod(lambda path: path)
        (self.root / "rankings/next-check.txt").write_text("2099-01-01")
        with patch.object(cycle.s, "environment"), patch.object(cycle.s, "command"), \
                patch.object(cycle.subprocess, "run"), patch.object(cycle,"collect"), \
                patch.object(cycle, "collect_official") as official:
            cycle.run_once(Local(), include_history=True)
            self.assertTrue(official.call_args.args[1])

    def test_summary_keeps_year_strictness_and_unit(self):
        page = html.fromstring("""<li><table><thead><tr><td></td><th>2025</th><th>2026</th></tr></thead>
          <tbody><tr><th>Median ATAR</th><td>92</td><td>–</td></tr>
          <tr><th>99 or above</th><td>2%</td><td>6 students</td></tr>
          <tr><th>95 or above</th><td>30%</td><td>25%</td></tr></tbody></table>
          <dl><dt>Note</dt><dd>The college gives it as "above" 99.</dd></dl></li>""")
        self.assertEqual(metrics(page, 2026), {"ATAR >99人": 6, "ATAR ≥95%": 25})
        self.assertEqual(metrics(page, 2027), {})
        page.xpath("//th")[0].text = "2026"
        self.assertEqual(metrics(page, 2026), {})

    def test_perth_requires_exact_cohort_and_eligible_denominator(self):
        body = b"""<title>Celebrating Excellence: Class of 2026</title>
        Perth College is proud to celebrate the outstanding achievements of our Class of 2026
        The 2026 cohort performed very well: 82% of eligible students achieving an ATAR of 80+"""
        self.assertEqual(extract("perth_college", 2026, body), {"ATAR ≥80%":82})
        self.assertFalse(extract("perth_college", 2025, body))
        with self.assertRaises(ValueError):
            extract("perth_college", 2026, body.replace(b"eligible", b"all"))

    def test_completion_is_not_an_atar(self):
        body = b"""<title>Prescott College Southern</title>
          congratulations to the class of 2026! We share that 100% of our Year 12 students successfully completed their SACE"""
        self.assertEqual(extract("prescott_south", 2026, body), {"SACE completion":100})
        self.assertFalse(extract("prescott_south", 2025, body))
