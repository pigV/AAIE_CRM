"""Offline regression for the SSCAI school report and coverage list."""
import ast
import html
from pathlib import Path
import re
import sqlite3
from types import SimpleNamespace
import unittest


class SSCAIReportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tree = ast.parse((Path(__file__).resolve().parents[1] / "app.py").read_text())
        methods = [fn for owner in tree.body if isinstance(owner, ast.ClassDef)
                   and owner.name in ("CRMHandler", "CRMLegacyHandler")
                   for fn in owner.body if isinstance(fn, ast.FunctionDef)
                   and (fn.name.startswith("school_ranking_") or fn.name in {
                       "school_plan_recent_academic_result_rows", "school_plan_latest_academic_metrics",
                       "school_plan_academic_results_context", "school_plan_overview_academic_results_text",
                       "school_plan_report_numeric_value", "academic_results_covered_schools"})]
        cls.ns = dict(re=re, esc=lambda x: html.escape(str(x)), can_access_module=lambda *a: True,
                      ACADEMIC_RESULTS_FULL_AUTO_STATES=["VIC"], page=lambda title, body, *args: body,
                      nas=SimpleNamespace(status=lambda: None))
        exec(compile(ast.Module(body=methods, type_ignores=[]), "app.py", "exec"), cls.ns)
        cls.handler = type("Handler", (), {fn.name: cls.ns[fn.name] for fn in methods})()

    def setUp(self):
        self.vce = dict(source_name="VCAA SSCAI", data_year="2026", median_score="25",
                        top_scores_percentage="0", result_metric_value="99",
                        result_metric_name="Percentage of satisfactory VCE completions")

    def test_rank_keeps_its_own_year(self):
        rows = [self.vce, dict(source_name="Better Education", data_year="2025", rank="12")]
        values = self.handler.school_plan_latest_academic_metrics({"raw": {"rankings": rows}})
        self.assertEqual((values["year"], values["rank_year"], values["rank"]), ("2026", "2025", 12))
        self.assertEqual((values["median"], values["top_scores"]), (25, 0))

    def test_suppression_does_not_turn_into_completion_or_four(self):
        for marker in ("< 4", "I/D", "-", None, ""):
            school = dict(state="VIC", rankings=[dict(self.vce, median_score=marker, top_scores_percentage=marker)])
            self.assertNotIn("中位分", self.handler.school_plan_overview_academic_results_text(school))
            values = self.handler.school_plan_latest_academic_metrics({"raw": school})
            self.assertIsNone(values["median"])
            self.assertIsNone(values["top_scores"])

    def test_no_third_party_fill_for_missing_official_score(self):
        rows = [dict(self.vce, median_score=None, top_scores_percentage=None),
                dict(source_name="Better Education", data_year="2026", median_score="38", rank="7")]
        merged = self.handler.school_ranking_merge_year_rows(rows)[0]
        self.assertFalse(merged["median_score"])
        self.assertEqual(merged["rank"], "7")

    def test_covered_list_uses_one_version_per_source(self):
        conn = sqlite3.connect(":memory:")
        self.addCleanup(conn.close)
        conn.row_factory = sqlite3.Row
        conn.executescript("""
            create table schools(id,school_name,suburb,postcode,sector_key,school_type,deleted_at,state);
            insert into schools values(1,'Example','Kew','3101','public','Secondary',null,'VIC');
            create table school_academic_rankings(id integer primary key,school_id,source_name,
                data_year,rank,median_score,top_scores_percentage,result_metric_value,
                result_metric_name,imported_at,review_status,version_number,is_latest_verified);
        """)
        for year, rank, median, top, completion, version, status in [
            ("2024", "99", None, None, None, 1, "Confirmed"),
            ("2025", "12", None, None, None, 1, "Confirmed"),
            ("2025", None, "38", "9.9", "99", 1, "Confirmed"),
            ("2026", None, "31", "8.2", "98", 1, "Confirmed"),
            ("2026", None, "25", "0", "100", 2, "Confirmed"),
            ("2026", None, "40", "99", "90", 3, "Rejected"),
        ]:
            conn.execute("insert into school_academic_rankings values(NULL,1,?,?,?,?,?,?,'satisfactory',?,?,?,1)",
                         ("Better Education" if rank else "VCAA SSCAI", year, rank, median, top,
                          completion, year, status, version))
        self.ns["db"] = SimpleNamespace(all=lambda sql, args: conn.execute(sql, args).fetchall())
        h = self.handler
        h.user, h.csrf, h.query, h.message = {}, "", {}, lambda: ("", "")
        output = []
        h.send_html = output.append
        h.academic_results_covered_schools("GET")
        for expected in ("2025 Better rank 12", "2026 Median VCE study score 25", "40+ 0%", "VCE completion 100%"):
            self.assertIn(expected, output[0])
        h.query = {"source": ["VCAA SSCAI"]}
        h.academic_results_covered_schools("GET")
        self.assertNotIn("Better rank 12", output[1])
