import unittest
from school_rankings.school_import import extract


class AnnualSchoolUpdates(unittest.TestCase):
    def test_wa_one_url_many_cohorts(self):
        for key, title, body, score in (
            ("bunbury", "Academic Results - Bunbury Catholic College",
             "2025 College Dux. 83.25 Median ATAR Across 43 ATAR students", 83.25),
            ("duncraig", "Year 11 & 12 - Duncraig Senior High School",
             "ATAR students achieved a median ATAR of 85.8 (2025 result)", 85.8),
            ("newman", "2025 WACE Results - Newman College",
             "the school achieved a median ATAR of 86", 86),
        ):
            page = f"<title>{title}</title>{body} Copyright 2026".encode()
            self.assertEqual(extract(key, 2025, page), {"Median ATAR":score})
            self.assertEqual(extract(key, 2026, page), {})

    def test_history_column_order(self):
        header = b"<title>Brisbane Girls Grammar School</title>Median 80 and above 90 and above 95 and above 99 and above "
        row = b"2026 96.05 95.49% 83.20% 58.61% 18.85% "
        page = header + row + b"2025 96.45 97.42% 84.55% 60.94% 20.17%"
        self.assertEqual(extract("bggs", 2025, page)["Median ATAR"], 96.45)
        self.assertEqual(extract("bggs", 2026, page)["ATAR ≥90%"], 83.2)
        for bad in (header+row+row, page.replace(b"95.49%", b"50%"), page.replace(b"80 and", b"70 and")):
            with self.assertRaises(ValueError):
                extract("bggs", 2026, bad)

    def test_nt_same_year(self):
        page = b"<title>Darwin High School</title>390 of our students successfully completed their NTCET in 2025. 38 Students achieved an Australian Tertiary Admissions Rank (ATAR) of 90 or more."
        self.assertEqual(extract("darwin",2025,page), {"NTCET awards":390,"ATAR ≥90人":38})
        self.assertEqual(extract("darwin",2026,page), {})

    def test_new_year_newsletter(self):
        page = b"<title>Issue 1 2026 - St Patrick's College</title>From the 2025 College graduates 25 students received an ATAR score of 90 or more. The College Dux in 2025 was Example with a TE Score of 115.8 and an ATAR of 99.45."
        self.assertEqual(extract("patricks",2025,page), {"Highest ATAR":99.45,"ATAR ≥90人":25})
        self.assertEqual(extract("patricks",2026,page), {})

    def test_adjusted_score_not_imported(self):
        page = b"<title>2024 SACE results - Blackfriars Priory School</title>following adjustments, Median ATAR 97.5"
        self.assertEqual(extract("blackfriars",2024,page), {})

    def test_radford_boundary(self):
        page = b"<title>Radford College</title>Class of 2026 following the release of the ACT Board of Senior Secondary Studies (BSSS) results. Congratulations. With a median ATAR of 87.45, 42.7% achieved an ATAR of 90 or above"
        self.assertEqual(extract("radford", 2026, page), {"Median ATAR":87.45,"ATAR ≥90%":42.7})
        self.assertEqual(extract("radford", 2025, page), {})
        self.assertEqual(extract("radford", 2026, page.replace(b"Congratulations", b"2025 results")), {})

    def test_partial_list(self):
        page = b"<title>Class of 2026 ATAR - Moreton Bay College</title>2026 Scholars ATAR Results Example 99.95"
        self.assertEqual(extract("moreton", 2026, page), {"Highest ATAR":99.95})
        self.assertEqual(extract("moreton", 2026, page.replace(b"99.95",b"99.90")), {})
