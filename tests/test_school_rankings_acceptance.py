"""Regression cases from the isolated school-ranking business review."""
import json
import sqlite3
import unittest
from unittest.mock import patch

from school_rankings import migrate, stage, transition, views


class RankingAcceptance(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        self.db.execute("pragma foreign_keys=on")
        migrate(self.db)
        with self.db:
            self.db.execute("""insert into directory values
                (1,'Test College','QLD','Private','','','Park','4000',0,'Unknown','','12')""")
        self.base = dict(school_id=1, state="QLD", year=2025, scope="QCE", source="School",
                         kind="school", metric="Median ATAR", value=91.4, url="https://example.org/a")

    def add(self, *changes):
        data = json.dumps([{**self.base, **r} for r in changes]).encode()
        return stage(self.db, "review.json", data, "fixture")[0]

    def release(self, bid):
        for action in ("Approved", "Released"):
            transition(self.db, bid, action, "review", "simulation")

    def test_display_query_matches_full_evidence_without_sql_sort(self):
        self.release(self.add({}, dict(year=2024, value=70), dict(year=2026, value=90)))
        self.add(dict(value=92.1, edition="corrected"))
        for preview in (False, True):
            full = views.read(self.db, preview)
            self.assertTrue(full[0]["raw"])
            sql = []
            self.db.set_trace_callback(sql.append)
            try:
                public = views.read(self.db, preview, display_only=True)
            finally:
                self.db.set_trace_callback(None)
            self.assertNotIn("ORDER BY", " ".join(sql).upper())
            self.assertNotIn("raw", public[0])
            self.assertEqual(public, [{key: r[key] for key in public[0]} for r in full])
            self.assertEqual([r["year"] for r in public], [2026, 2025, 2024])
            self.assertEqual(public[1]["value"], 92.1 if preview else 91.4)
            for query in ({"year": "2025"}, {"mode": "latest", "export": "csv"}):
                self.assertEqual(views.school_list(self.db, query, full),
                                 views.school_list(self.db, query, public))
            self.assertEqual(views.performance(self.db, {}, [1], full),
                             views.performance(self.db, {}, [1], public))

    def listing(self, **q):
        return views.school_list(self.db, {"year":"2025", **q}, views.read(self.db))

    def pair(self):
        return self.add(dict(scope="QCE · 已确认", edition="corrected"),
                        dict(scope="QCE · 其他来源", value=91.3))

    def test_snapshot_is_independent_of_preview(self):
        self.add({})
        sites = {1: ("已核对", [dict(provider="00123X", course="11111A")])}
        with patch.object(views, "registry", return_value=("2026-11-02", sites)):
            h, row = self.listing(cricos="Valid", export="csv")
            self.assertEqual(row[3:5], ["No", "Valid"])
            self.assertEqual(row[9], "Data Unavailable")
            self.assertEqual(row[h.index("CRICOS 机构号")], "00123X")
            self.assertNotIn("91.4", self.listing())

    def test_median_batch_and_invalid_source(self):
        for b in (self.pair(), self.add(dict(value="PNO", kind="bad"))):
            self.assertIn("#"+str(b), views.manage(self.db, {"batch":str(b)}, "test"))

    def test_split_requires_review_preserves_other_and_undo(self):
        b = self.pair()
        self.assertIn("拆出已确认值", views.manage(self.db, {"batch":str(b)}, "test"))
        with self.assertRaises(ValueError):
            transition(self.db, b, "Approved", "test", "blocked")
        for reason in ("", " "):
            with self.assertRaises(ValueError):
                views.split_confirmed(self.db, b, "test", reason)
        new = views.split_confirmed(self.db, b, "test", "separate sources")
        self.assertFalse(views.read(self.db))
        self.assertEqual(self.db.execute("select value from facts where batch=?", (b,)).fetchone()[0], 91.3)
        with self.assertRaises(ValueError):
            views.split_confirmed(self.db, b, "test", "duplicate")
        with self.assertRaises(ValueError):
            transition(self.db, b, "Approved", "test", "blocked")
        self.release(new)
        self.assertEqual([r["value"] for r in views.read(self.db)], [91.4])
        self.assertEqual(len(views.read(self.db, True)), 2)
        transition(self.db, new, "Reverted", "test", "undo")
        self.assertFalse(views.read(self.db))

    def test_year_and_adopted_value(self):
        self.release(self.add({}, dict(year=2026, value=90), dict(scope="QCE · 已确认", edition="corrected", value=85.7)))
        self.assertIn("/schools/1?year=2025", self.listing())
        body = views.performance(self.db, {"year":"2025"}, [1], views.read(self.db))
        self.assertIn("采用值", body)
        self.assertNotIn("其他来源", body)
        self.assertIn("参考值", body)
        self.assertNotIn("2026 年 Median ATAR", body)

    def test_public_pages_keep_scores_and_hide_provenance(self):
        self.base["scope"] = "PrivateScope"
        self.release(self.add(dict(source="PrivateFeed"), dict(metric="Cohort", value=55),
                              dict(metric="rank", value=3), dict(metric="rank", value=4, year=2024)))
        old = dict(directory="独立目录", scope="obsolete", source="legacy", edition="provisional")
        body = self.listing(**old)
        self.assertEqual(body, self.listing())
        self.assertIn("91.4", body)
        detail = views.performance(self.db, {"year":"2025"}, [1], views.read(self.db))
        self.assertIn("<circle", detail)
        for page in (body, detail, self.listing(metric="Cohort")):
            for word in ("学校目录", "来源", "口径", "版本", "PrivateFeed", "example.org",
                         "PrivateScope", "complete", 'name="directory"', 'name="edition"', 'name="source"', 'name="scope"'):
                self.assertNotIn(word, page)
        _, record = self.listing(export="csv")
        self.assertIn("PrivateFeed", record)
        self.assertIn("PrivateScope", record[12])
        self.assertEqual(len(self.listing(export="csv", **old)), 1)

    def test_simplified_filters_keep_international_and_cricos_independent(self):
        body = self.listing()
        for text in ('name="year"', 'name="international"', '接收', '不接收',
                     'CRICOS 注册状态', '添加其他学校进行对比', '国际生 No'):
            self.assertIn(text, body)
        for text in ('成绩年度', '城市 / 地区', 'name="mode"', 'name="area"', '跨页或跨州添加学校'):
            self.assertNotIn(text, body)
        self.assertEqual(body, self.listing(area="elsewhere", mode="old"))
        self.assertIn("共 1 所", self.listing(international="0", cricos="Unknown"))
        self.assertIn("共 0 所", self.listing(international="1"))
        self.assertIn("共 0 所", self.listing(international="0", cricos="Valid"))
        self.assertEqual(len(self.listing(area="elsewhere", export="csv")), 1)

    def test_latest_by_default_never_carries_ranks_or_future_results(self):
        self.release(self.add(dict(year=2024, value=82), dict(year=2026, value=98),
                              dict(year=2024, metric="rank", value=4),
                              dict(year=2024, metric="Cohort", value=55)))
        body = self.listing()
        self.assertIn("82分", body)
        self.assertIn("2024 年 · 2025 年暂无该项", body)
        self.assertIn("Not Published", body)
        self.assertNotIn("98分", body)
        self.assertIn("共 0 所", self.listing(hi="10"))
        self.assertIn("共 0 所", self.listing(metric="Cohort"))
        self.assertIn("98分", self.listing(year="2026", metric="Median ATAR"))
        self.assertIn("mode=latest", body)
        self.assertEqual(self.listing(export="csv")[1][9], "Data Unavailable")
        self.assertEqual(self.listing(export="csv", mode="latest")[1][9], "Median ATAR 82分")

    def test_registration_labels_and_legacy_filter(self):
        with patch.object(views, "registry", return_value=("", {})):
            body = self.listing()
            self.assertIn("已核实注册", body)
            self.assertIn("尚未核实", body)
            self.assertNotIn("注册无效", body)
            self.assertIn("共 1 所", self.listing(cricos="Unknown"))
            self.assertIn("共 0 所", self.listing(cricos="Valid"))
            self.db.execute("update directory set cricos='Invalid'")
            self.assertIn("注册无效", self.listing(cricos="Invalid"))
        sites = [{"provider":"001", "course":"002"}]
        with patch.object(views, "registry", return_value=("2026-11-02", {1: ("已核对", sites)})):
            self.assertIn("共 1 所", self.listing(cricos="Valid"))
            self.assertNotIn("注册无效", self.listing())
            self.assertEqual(self.listing(export="csv")[1][4], "Valid")

    def test_range_before_group_choice(self):
        self.release(self.add(dict(metric="rank", scope="女生组", value=4),
                              dict(metric="rank", scope="男生组", value=7),
                              dict(metric="rank", scope="女生组", year=2024, value=6)))
        _, row = self.listing(lo="1", hi="5", export="csv")
        self.assertEqual(row[5:8], ["4", "6", "↑ 2"])
        self.assertIn("女生组", row[12])
        self.assertEqual(self.listing(lo="6", export="csv")[1][5], "7")
        self.assertEqual(len(self.listing(hi="3", export="csv")), 1)

    def test_context_is_not_score(self):
        self.release(self.add(dict(metric="Cohort", value=55)))
        h, row = self.listing(export="csv")
        self.assertEqual(row[9], "Data Unavailable")
        self.assertIn("55人", row[h.index("辅助指标")])
        self.assertIn("55人", self.listing(metric="Cohort"))
        self.assertIn("有学术成绩</small><b>0", self.listing(metric="Cohort"))
        self.assertEqual(len(self.listing(year="2026", mode="latest", metric="Cohort", export="csv")), 1)

    def test_cells_not_capped_by_global_mobile_css(self):
        self.assertIn(".sr .scroll table td", views.CSS)
        self.assertIn("max-width:none", views.CSS)

    def test_figma_list_preserves_school_actions_and_filters(self):
        self.release(self.add(dict(metric="rank", value=3)))
        body = self.listing()
        self.assertIn("<h2>学校排名</h2>", body)
        self.assertEqual(body.count('class="kpi"'), 4)
        self.assertIn('aria-label="学校排名筛选"', body)
        self.assertIn('name="id"', body)
        self.assertIn('action="/school-rankings/compare"', body)
        self.assertIn("没有符合条件的学校", self.listing(q="not-a-match"))
        self.assertIn('aria-label="排名结果翻页"', body)

    def test_figma_detail_preserves_academic_history(self):
        self.release(self.add({}))
        body = views.performance(self.db, {"year":"2025"}, [1], views.read(self.db))
        self.assertIn("<h2>学术成绩</h2>", body)
        for item in ("Academic Performance", "全国查询", "历年明细", "91.4分", 'name="span"', 'name="metric"'):
            self.assertIn(item, body)
