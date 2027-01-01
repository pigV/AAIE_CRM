"""Offline regression for the WA table and dated school announcements."""
import unittest
from datetime import date
from school_rankings.school_pages import targets, SITES
from school_rankings.school_import import extract


class ExtendedCoverage(unittest.TestCase):
    page = b"""<title>Senior Secondary Albany Senior High School</title>
        Albany Senior High School (4001)
        <h2>Year 12 Pathways</h2><table><tr><th></th><th>Y12 Students</th><th>ATAR Only</th></tr>
        <tr><td>2025</td><td>141</td></tr></table>
        <h2>WACE Achievement</h2><table>
        <tr><th></th><th>Eligible Year 12 Students</th><th>Percentage achieving WACE</th></tr>
        <tr><td>2024</td><td>107</td><td>85%</td></tr>
        <tr><td>2025</td><td>118</td><td>88%</td></tr></table>"""

    def test_wa_year_and_denominator(self):
        self.assertEqual(extract("wa4001", 2025, self.page), {"WACE completion": 88})
        self.assertEqual(extract("wa4001", 2026, self.page), {})
        for bad in (self.page.replace(b"141", b"110"), self.page.replace(b"4001", b"4002"),
                    self.page.replace(b"2024", b"2025"), self.page.replace(b"88%", b"88"),
                    self.page.replace(b"88%", b"101%"), self.page.replace(b"118", b"19"),
                    self.page.replace(b"Eligible", b"Total"), self.page.replace(b"Albany", b"East Albany")):
            with self.assertRaises(ValueError):
                extract("wa4001", 2025, bad)

    def test_annual_coverage(self):
        plan = list(targets(date(2026, 12, 20), True))
        self.assertEqual({SITES[k][0] for k, y, url in plan}, set("WA VIC NSW SA QLD ACT NT TAS".split()))
        self.assertGreaterEqual(len({u for k, y, u in plan if k.startswith("wa")}), 101)
        self.assertEqual(len(set((SITES[k][0], u, y) for k, y, u in plan)), len(plan))
        self.assertIn(("wa4001", 2027, SITES["wa4001"][4]), list(targets(date(2027, 12, 1))))

    def test_dated_ccgs(self):
        page = b"<title>Academic Results | Christ Church Grammar School</title>The 2025 cohort performed with exceptional distinction, achieving a median ATAR of 92.1."
        self.assertEqual(extract("christ", 2025, page), {"Median ATAR": 92.1})
        self.assertEqual(extract("christ", 2026, page), {})
        with self.assertRaises(ValueError):
            extract("christ", 2025, page + page.replace(b"92.1", b"92.5"))

    def test_specific_cohorts(self):
        cases = [
            ("somerset", "Somerset College Class of 2026", "The median ATAR for the 2026 Year 12 cohort is 96.2", "Median ATAR", 96.2),
            ("girton", "Girton Class of 2026 Rises Together - Girton Grammar School", "a median ATAR of 83.55", "Median ATAR", 83.55),
            ("kinross", "2026 HSC Achievements | Kinross Wolaroi School", "with an excellent median ATAR of 78.65", "Median ATAR", 78.65),
            ("ravenswood", "2026 Academic Results - Ravenswood School For Girls", "92.30 Combined Median ATAR 91.45 HSC Median ATAR 94.65 IB Median ATAR", "Median ATAR", 91.45),
        ]
        for key, title, text, metric, value in cases:
            data = f"<title>{title}</title>{text}".encode()
            self.assertEqual(extract(key, 2026, data), {metric: value})
            with self.assertRaises(ValueError):
                extract(key, 2025, data)


    def test_redirect_is_specific_to_the_department_robots_file(self):
        from school_rankings.public_fetch import get
        from unittest.mock import patch, Mock
        moved = Mock(stdout=b"ignored\n302 https://www.education.wa.edu.au/robots.txt")
        with patch("school_rankings.public_fetch.subprocess.run", side_effect=[
            moved, Mock(stdout=b"User-agent: *\n200 "), moved, Mock(stdout=b"\n302 https://unrelated.invalid/"),
        ]) as call:
            robots = "https://www.det.wa.edu.au/robots.txt"
            self.assertEqual(get(robots), b"User-agent: *")
            self.assertEqual(call.call_args.args[0][-1], "https://www.education.wa.edu.au/robots.txt")
            for url in (SITES["wa4001"][4], robots):
                with self.assertRaisesRegex(ValueError, "302"):
                    get(url)
            self.assertEqual(call.call_count, 4)

    def test_history_scheduled_even_after_late_start(self):
        from tools.school_ranking_cycle import history_due
        from tempfile import TemporaryDirectory
        from pathlib import Path
        with TemporaryDirectory() as root:
            stamp = Path(root) / "last"
            self.assertTrue(history_due(stamp, date(2026, 12, 20)))
            stamp.write_text("2026-12-14")
            self.assertFalse(history_due(stamp, date(2026, 12, 20)))
            self.assertTrue(history_due(stamp, date(2026, 12, 21)))
            self.assertTrue(history_due(stamp, date(2026, 12, 22)))

    def test_flinders_both_spellings(self):
        for year, label, value in [(2025, "ATAR", 92.28),
                                   (2026, "Australian Tertiary Admission Rank (ATAR)", 90.85)]:
            page = (f"<title>Flinders Class of {year} Achieve Top ATARs</title>"
                    f"Matthew Flinders Anglican College, median {label} of {value}.")
            self.assertEqual(extract("flinders", year, page.encode()), {"Median ATAR": value})
            with self.assertRaises(ValueError):
                extract("flinders", year, (page + " median ATAR of 83.5").encode())
