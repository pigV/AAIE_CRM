import unittest
from school_rankings.school_import import extract
from school_rankings.views import pick, num


class ExpandedSchoolPages(unittest.TestCase):
    def test_decisions(self):
        for scope, value, shown in [('TCE', 85.7, '85.70分'), ('QCE', 91.4, '91.4分')]:
            old = dict(year=2025, scope=scope, metric="Median ATAR", value=89.95,
                       edition="complete", kind="school", unit="分")
            chosen = dict(old, scope=scope+" · 已确认", value=value, edition="corrected")
            for rows in ([old, chosen], [chosen, old]):
                self.assertEqual(num(pick(rows, 2025, None)), shown)
                self.assertIs(pick(rows, 2025, "Median ATAR"), chosen)
                self.assertIsNone(pick(rows, 2024, None))
                self.assertIsNone(pick(rows, 2025))
            self.assertIs(pick([old], 2025, None), old)

    def test_clayfield(self):
        page = b"<title>Clayfield College 2026</title>Highest ATAR of 99.25 Median ATAR of 90 49% of ATAR candidates obtained an ATAR greater than or equal to 90"
        self.assertEqual(extract("clayfield", 2026, page),
                         {"Median ATAR":90, "Highest ATAR":99.25, "ATAR ≥90%":49})
        for other in (page.replace(b"2026", b"2025"), page.replace(b"Clayfield", b"Other"),
                      page+b" Median ATAR of 80", page.replace(b"90 ", b"90% ")):
            with self.assertRaises(ValueError):
                extract("clayfield", 2026, other)

    def test_darwin(self):
        page = b"<title>Darwin High School</title>390 of our students successfully completed their NTCET in 2025. Copyright 2026"
        self.assertEqual(extract("darwin", 2026, page), {})
        self.assertEqual(extract("darwin", 2025, page), {"NTCET awards":390})
        with self.assertRaises(ValueError):
            extract("darwin", 2025, page+page)

    def test_programs(self):
        for key, title, line, expected in [
            ("friends", "The Friends' School", "median TCE ATAR for all students studying the TCE was 92.3. Combined median ATAR of 92.05", 92.3),
            ("mercedes", "Mercedes College", "resulting in a median ATAR of 83.2", 83.2),
            ("ignatius", "Saint Ignatius College", "The median ATAR was 91.6 (up from 88.5)", 91.6),
            ("mackillop", "St Mary MacKillop College", "Median ATAR this year was 76.7", 76.7),
        ]:
            data = f"<title>{title} 2025</title>{line}".encode()
            self.assertEqual(extract(key, 2025, data), {"Median ATAR":expected})

