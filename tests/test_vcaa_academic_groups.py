"""Exercise the actual Admin publisher without starting any CRM service."""
import ast
import json
import unittest

import academic_groups as ag
from tests.test_academic_verified_preservation import ROOT, FixtureDB, is_expired, safe_compare


class GroupTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tree = ast.parse((ROOT / "app.py").read_text())
        node = next(n for n in tree.body if isinstance(n, ast.FunctionDef)
                    and n.name == "academic_results_auto_publish_matched_rows")
        ns = dict(now_iso=lambda: "now", is_expired=is_expired, safe_compare=safe_compare, json=json)
        exec(compile(ast.Module(body=[node], type_ignores=[]), "exact-publisher", "exec"), ns)
        cls.publisher = staticmethod(ns[node.name])

    def setUp(self):
        self.db = FixtureDB()
        self.addCleanup(self.db.conn.close)
        for gid in (1, 2):
            self.db.execute("""INSERT INTO school_academic_groups VALUES(?,1,?,?,?,?,'gender','TEST',?)""",
                            (gid, ag.SOURCE, str(gid), f"Official {gid}", f"Group {gid}", gid))

    def draft(self, version, groups=(1, 2)):
        batch = self.db.execute("""INSERT INTO school_ranking_imports(source_name,source_type,original_filename,
            stored_file_path,imported_at,updated_at,state,data_year,ranking_system,version_key,version_number)
            VALUES(?,'official_academic_results','synthetic','synthetic','now','now','VIC','2026','VCE',?,?)""",
                                (ag.SOURCE, f"version-{version}", version))
        ids = []
        for gid in groups:
            name = f"Official {gid}"
            raw = dict(School=name, Locality="TEST")
            raw.update(zip(ag.METRICS.values(), [32, 0, 100]))
            ids.append(self.db.execute("""INSERT INTO school_ranking_import_rows(import_id,row_number,
                school_name_raw,suggested_school_id,match_status,data_year,median_score,top_scores_percentage,
                result_metric_name,result_metric_value,raw_row_json,created_at,updated_at,group_id)
                VALUES(?,?,?,1,'Matched','2026','32','0',?,'100',?,'now','now',?)""",
                                       (batch, gid, name, ag.COMPLETION, json.dumps(raw), gid)))
        return batch, ids

    def publish(self, batch, ids, changes=None):
        return self.publisher(self.db, batch, 1, session_token="synthetic-session", csrf_token="synthetic-csrf",
                              selected_row_ids=ids, row_overrides=changes)

    def test_scoped_ranks_do_not_become_whole_school_ranks(self):
        row = {"rank": 8, "rank_groups": [{"display_name": "Campus A", "rank": 12},
                                          {"display_name": "Campus B", "rank": 17}]}
        self.assertEqual(ag.rank_text(row), "Campus A #12 · Campus B #17")
        self.assertEqual(ag.rank_text({"rank": 8}), "8")
        self.assertEqual(ag.rank_text({}), "")

    def test_replace_only_one_group(self):
        batch = self.draft(2)
        self.publish(*batch)
        self.publish(*batch)
        self.publish(*self.draft(3, (2,)))
        records = self.db.all("""SELECT group_id, version_number, is_latest_verified FROM school_academic_rankings
                                 WHERE group_id IS NOT NULL ORDER BY id""")
        self.assertEqual([tuple(r) for r in records], [(1, 2, 1), (2, 2, 0), (2, 3, 1)])
        with self.assertRaises(ValueError):
            self.publish(*self.draft(2, (2,)))
        self.assertEqual(2, len(ag.published(self.db)[1]["2026"]))

    def test_same_version_conflict(self):
        self.publish(*self.draft(2))
        with self.assertRaises(ValueError):
            self.publish(*self.draft(2, (1,)))

    def test_override_rejected_atomically(self):
        batch, ids = self.draft(2)
        for changes in [{"school_id": 2}, {"school_name_raw": "Official 1"}, {"rank": "1"}]:
            with self.assertRaises(ValueError):
                self.publish(batch, ids, {ids[-1]: changes})
            self.assertFalse(ag.published(self.db))

    def test_no_suppression_fallback_or_fake_trend(self):
        raw = dict(zip(ag.METRICS.values(), ["I/D", "< 4", 100]))
        raw.update(School="Official 1", Locality="TEST")
        row = {"raw": raw}
        ag.bind_upload({"Official 1": dict(id=1, official_name="Official 1", locality="TEST")}, row)
        self.assertEqual(("", "", "100"), tuple(row[k] for k in ag.METRICS))
        self.assertEqual("0%", ag.display(0, "%"))
        self.assertEqual("—", ag.display("< 4", "%"))
        with self.assertRaises(ValueError):
            ag.bind_upload({"Official 1": dict(id=1, official_name="Official 1", locality="WRONG")}, row)
        series = [dict(display_name="Group", group_code="boys", data_year=y, median_score=score)
                  for y, score in [(2024, "32"), (2025, "I/D"), (2026, "34")]]
        chart = ag.group_plot(series, *ag.FIELDS[0])
        self.assertNotIn("<line", chart)
        self.assertEqual(2, chart.count('class="vcaa-value-bar"'))
        self.assertIn("2025 Group —", chart)
        self.assertNotIn("2025 Group 0", chart)

    def test_three_consistent_colours_scales_and_exact_zero(self):
        groups = [dict(group_code=code, display_name=code, data_year="2026",
                       median_score="37", top_scores_percentage="0", result_metric_value="100")
                  for code in ("girls", "boys", "pangea")]
        graph = ag.grouped_graph([{"academic_groups": groups}])
        self.assertEqual(graph.count('class="vcaa-value-bar"'), 9)
        for colour in ("#2463D3", "#BE397C", "#098375"):
            self.assertIn(colour, graph)
            self.assertEqual(graph.count(f'rx="3" fill="{colour}"'), 3)
        self.assertIn('height="83.620"', graph)
        self.assertIn('height="0.000"', graph)
        self.assertIn('height="113.000"', graph)
        self.assertIn("0%", graph)
        self.assertEqual("", ag.grouped_graph([]))
        self.assertEqual("<td>—</td>", ag.score_cell({"median_score": "I/D"}, *ag.FIELDS[0]))

    def test_grouped_and_ordinary_schools_in_same_dashboard(self):
        self.publish(*self.draft(2))
        rows = [{"name":"School A", "raw":{"rankings":[{"data_year":"2026",
                 "academic_groups": ag.published(self.db)[1]["2026"]}]}},
                {"name":"School B", "raw":{"rankings":[{"source_name":ag.SOURCE, "data_year":"2026",
                 "median_score":"33","top_scores_percentage":"14.3","result_metric_value":"100"}]}}]
        markup = ag.comparison_table(rows, lambda _: "unexpected")
        self.assertEqual(markup.count("<article"), 2)
        self.assertEqual(markup.count("全校</strong>"), 1)
        self.assertIn("14.3%", markup)
        self.assertIn("Group 2", markup)
        self.assertNotIn("unexpected", markup)

    def test_keep_ranking_separate_and_html_escaped(self):
        self.publish(*self.draft(2))
        rows = [{"data_year":"2026", "source_name":ag.SOURCE,
                 "academic_groups":ag.published(self.db)[1]["2026"]},
                {"data_year":"2024", "source_name":"Better Education", "rank":"42"}]
        rows[0]["academic_groups"][0]["official_name"] = "<bad>"
        html = ag.report(rows)
        self.assertIn("2024 年第 42 名", html)
        self.assertNotIn("2026 年第", html)
        self.assertIn("&lt;bad&gt;", html)
        self.assertNotIn("ATAR", html)
