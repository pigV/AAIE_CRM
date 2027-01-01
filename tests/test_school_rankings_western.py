import unittest
from datetime import date

from school_rankings import UNITS, validate
from school_rankings.school_pages import targets, SITES
from school_rankings.school_import import extract


class WesternSchoolResults(unittest.TestCase):
    def page(self, key, body, year=2025, heading=""):
        title = heading + SITES[key][2]
        return extract(key, year, f"<title>{title}</title><p>{body}</p>".encode())

    def test_cutoff_types(self):
        for op in (">", "≥"):
            for unit in ("人", "%"):
                metric = "ATAR " + op + "98" + unit
                self.assertEqual(UNITS[metric], unit)
                row = dict(metric=metric, state="WA", year="2025", value="11", unit=unit,
                           evidence="source", scope="WACE", kind="school", source="School")
                self.assertEqual(validate(row)[0], 11)
                for bad in (dict(unit="分"), dict(value="101" if unit=="%" else "11.5")):
                    with self.assertRaises(ValueError):
                        validate(dict(row, **bad))

    def test_hilda_strict_percentages(self):
        body = ("In 2025, St Hilda’s students achieved outstanding academic results, including "
                "11% with an ATAR above 98, 35% above 95 and 61% above 90 and 82% above 80.")
        self.assertEqual(self.page("sthildas", body),
                         {"ATAR >98%":11, "ATAR >95%":35, "ATAR >90%":61, "ATAR >80%":82})
        self.assertEqual(self.page("sthildas", body+" 2026 applications", 2026), {})
        for bad in (body*2, body.replace("11%", "51%"), body.replace("82%", "108%"),
                    body.replace("above 98", "98 or above"), body.replace("80.", "80.5.")):
            with self.assertRaises(ValueError):
                self.page("sthildas", bad)

    def test_all_saints_eligible_students(self):
        body = ("Our 2025 Results 4% of our eligible cohort achieved an ATAR of 99 or above "
                "9.5% of our eligible cohort achieved an ATAR of 98 or above "
                "21% achieved an ATAR of 95 or above 47% of eligible ASC students achieved an ATAR of 90 or above.")
        self.assertEqual(self.page("allsaints", body)["ATAR ≥98%"], 9.5)
        self.assertFalse(self.page("allsaints", body, 2024))
        with self.assertRaises(ValueError):
            self.page("allsaints", body.replace("9.5%", "1.5%"))

    def test_john_counts_not_state_percentiles(self):
        body = ("The Class of 2025 demonstrated exceptional capability, with 42 students achieving "
                "an ATAR of 90 or above (top 10% statewide), 21 achieving 95 or above (top 5%), "
                "10 achieving 98 or above (top 2%), and three reaching 99 or above (top 1%).")
        self.assertEqual(self.page("johnxxiii", body),
                         {"ATAR ≥90人":42,"ATAR ≥95人":21,"ATAR ≥98人":10,"ATAR ≥99人":3})
        with self.assertRaises(ValueError):
            self.page("johnxxiii", body.replace("10 achieving", "10% achieving"))
        self.assertFalse(self.page("johnxxiii", body, 2026))

    def test_stmarks_hale(self):
        body = "Class of 2025: Median ATAR 89.45; Top score of 99.85."
        self.assertEqual(self.page("stmarks",body), {"Median ATAR":89.45,"Highest ATAR":99.85})
        with self.assertRaises(ValueError):
            self.page("stmarks",body.replace("99.85","79.85"))
        note = "In 2025, 97% of Hale students achieved the Western Australian Certificate of Education (WACE)."
        self.assertEqual(self.page("hale",note), {"WACE completion":97})
        self.assertFalse(self.page("hale",note,2026))

    def test_annual_headings_and_operators(self):
        title = "2025 Year 12 Student Successes - "
        for phrase, metric in [("ranking of over 90","ATAR >90人"),("of 90 or above","ATAR ≥90人")]:
            body = "eight students who achieved an ATAR " + phrase + "."
            self.assertEqual(self.page("mindarie",body,heading=title), {metric:8})
            self.assertFalse(self.page("mindarie",body,2026,title))
            with self.assertRaises(ValueError):
                self.page("mindarie",body+" 2024 Year 12 Student Successes",heading=title)
        text = ("WACE achievement of 99.1%, placing Chisholm in the top 10 CEWA schools for WACE achievement "
                "24% of ATAR students achieved an ATAR of 90 or above.")
        heading = "2025 WACE Results – "
        self.assertEqual(self.page("chisholm",text,heading=heading), {"WACE completion":99.1,"ATAR ≥90%":24})
        self.assertFalse(self.page("chisholm",text,2024,heading))

    def test_target_urls_and_identity(self):
        keys = {"allsaints", "johnxxiii", "sthildas", "stmarks", "hale", "chisholm", "mindarie"}
        pages = [(k,y,url) for k,y,url in targets(date(2026,12,20),True) if k in keys]
        self.assertEqual(len(pages),21)
        self.assertEqual(len({url for _,_,url in pages}),11)
        with self.assertRaisesRegex(ValueError, "学校名称"):
            extract("johnxxiii",2025,b"<title>Other</title>")

