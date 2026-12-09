from datetime import date
import sqlite3
import unittest
from unittest.mock import patch

from revenue import k12_fee_refresh as fees
from revenue.repository import RevenueRepository


VIC = "https://www.study.vic.gov.au/en/international-student-program/support-and-payments/school-fees"
VIC_TEXT = """
School Fees 2027 - Study Victoria
The requirement to pay international student tuition fees depends on the student's visa subclass.
Standard Tuition Fees
School level Grade / Year Level Annual Fee (AUD)
Primary Prep - Grade 6 $17,000
Junior Secondary Years 7 - 10 $20,580
Senior Secondary Years 11 - 12 $23,100
Victorian College of the Arts Secondary School
Junior Secondary Years 7 - 10 $27,930
Senior Secondary Years 11 - 12 $31,343
Non-Tuition Fees Application Fee $300 Homestay Fee $400
"""
TODAY = date(2026, 12, 9)


class AuthorityFeeRefreshTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE schools(id INTEGER PRIMARY KEY, school_name, sector_key, state,
                                 accepted_international_year_levels, deleted_at);
            CREATE TABLE school_fees(id INTEGER PRIMARY KEY, school_id, source_name, source_type, source_url,
                 fetched_at, review_status, fee_type, year_level, amount, currency, fee_year, notes,
                 created_at, updated_at);
            CREATE TABLE revenue_audit_events(id INTEGER PRIMARY KEY, uid, action, aggregate_type, aggregate_uid,
                                              after_json, actor_user_id, occurred_at);
            CREATE TABLE revenue_idempotency_receipts(uid, idempotency_key, command_type, aggregate_type,
                                        aggregate_uid, request_hash, result_json, actor_user_id, occurred_at);
            CREATE TABLE revenue_outbox_events(uid, aggregate_type, aggregate_uid, event_type, payload_json, created_at);
            CREATE TABLE revenue_contract_versions(contract_group_id,status,effective_from,effective_to);
            CREATE TABLE revenue_contract_groups(id,revenue_entity_id,contract_kind);
            CREATE TABLE revenue_entity_provider_links(revenue_entity_id,school_id,effective_to);
            CREATE TABLE revenue_rule_snapshots(uid,source_rule_uid,canonical_json);
            CREATE TABLE revenue_documents(uid,document_kind);
            INSERT INTO schools VALUES
              (1,'Primary School','public','VIC','["Prep / Foundation","Year 3"]',NULL),
              (2,'Secondary School','public','VIC','["Year 7","Year 12"]',NULL),
              (3,'Victorian College of the Arts Secondary School','public','VIC','["Year 9"]',NULL),
              (4,'Private College','private','VIC','["Year 12"]',NULL),
              (5,'ACT College','public','ACT','["Year 12"]',NULL),
              (6,'Unverified School','public','VIC','["Unknown"]',NULL),
              (7,'Unapproved School','public','VIC','["Year 7"]',NULL);
            INSERT INTO school_fees(school_id,source_name,review_status,year_level,fee_year,amount)
                VALUES(5,'manual','Confirmed','Year 12','2026','15000.00');
            INSERT INTO revenue_contract_groups VALUES (1,1,'direct_commission'),(2,2,'direct_commission');
            INSERT INTO revenue_contract_versions VALUES
                    (1,'active','2025-01-01','2027-12-31'),(2,'active','2025-01-01','2026-12-31');
            INSERT INTO revenue_entity_provider_links VALUES (1,4,NULL),(2,7,NULL);
            INSERT INTO revenue_documents VALUES ('doc-v','school_commission_signed_contract'),
                                                 ('doc-a','school_commission_signed_contract');
            INSERT INTO revenue_rule_snapshots VALUES
              ('vic','doc-v','{"pilot_simulation":true}'), ('act','doc-a','{"pilot_simulation":true}');
            INSERT INTO revenue_audit_events(action,aggregate_uid,after_json) VALUES
              ('institution_commission_terms_confirmed','vic',
               '{"target":["authority","VIC"],"start":"2026-01-01","end":"2027-12-31"}'),
              ('institution_commission_terms_confirmed','act',
               '{"target":["authority","ACT"],"start":"2026-01-01","end":"2027-12-31"}');
            """)
        self.repo = RevenueRepository(self.db)

    def run_refresh(self, fetch, today=TODAY):
        with patch("business_changes.revenue.publish_revenue_receipt"):
            return fees.refresh(self.repo, today=today, sources={}, fetch=fetch, actor=1,
                                simulation=True, authority_schools={"VIC": {1, 2, 3, 4, 5, 6}})

    def test_manual_refresh_writes_one_school_and_reuses_unchanged_rows(self):
        refresh = getattr(fees, "refresh_school_on_demand", None)
        self.assertIsNotNone(refresh, "annual school page must support a single-school refresh")
        args = dict(school_id=2, year=2027, sources={}, fetch=lambda _: VIC_TEXT, actor=1,
                    simulation=True, authority_schools={"VIC": {1, 2, 3}})
        with patch("business_changes.revenue.publish_revenue_receipt"):
            first = refresh(self.repo, request_id="manual-one", **args)
            repeated = refresh(self.repo, request_id="manual-two", **args)
        self.assertEqual((first["status"], first["changed_count"]), ("updated", 2))
        self.assertEqual((repeated["status"], repeated["changed_count"]), ("unchanged", 0))
        self.assertEqual([tuple(row) for row in self.db.execute(
            "SELECT school_id, year_level, amount FROM school_fees WHERE source_name=? ORDER BY id",
            (fees.SOURCE_NAME,))], [(2, "Year 7", "20580.00"), (2, "Year 12", "23100.00")])

    def test_manual_refresh_preserves_manual_when_year_does_not_match(self):
        refresh = getattr(fees, "refresh_school_on_demand", None)
        self.assertIsNotNone(refresh)
        with patch("business_changes.revenue.publish_revenue_receipt"):
            result = refresh(self.repo, school_id=5, year=2026, request_id="manual-act",
                             sources={5: "https://authority.example.test/fees"},
                             fetch=lambda _: VIC_TEXT, actor=1, simulation=True)
        self.assertEqual(result["status"], "pending_publication")
        self.assertEqual(self.db.execute("SELECT amount FROM school_fees").fetchall()[0][0], "15000.00")

    def test_matching_authority_uses_exact_school_grades_and_separate_vcass_table(self):
        fetched = []
        self.run_refresh(lambda url: fetched.append(url) or VIC_TEXT)
        self.assertEqual(fetched, [VIC])
        self.assertEqual([tuple(row) for row in self.db.execute(
            "SELECT school_id,year_level,amount FROM school_fees WHERE source_name=? ORDER BY school_id,year_level",
            (fees.SOURCE_NAME,))], [(1,"Prep / Foundation","17000.00"), (1,"Year 3","17000.00"),
                                    (2,"Year 12","23100.00"), (2,"Year 7","20580.00"), (3,"Year 9","27930.00")])

    def test_unknown_year_and_mixed_fee_labels_hold_all_eligible_fee_rows(self):
        for document in (VIC_TEXT.replace("School Fees 2027", "School Fees 2026"),
                         VIC_TEXT.replace("Annual Fee (AUD)", "Fee incl boarding (AUD)")):
            results = self.run_refresh(lambda _url: document)
            self.assertTrue(results)
            self.assertEqual({row["status"] for row in results}, {"pending_publication"})
            self.assertEqual(self.db.execute("SELECT count(*) FROM school_fees").fetchone()[0], 1)
            self.db.execute("DELETE FROM revenue_idempotency_receipts")
            self.db.execute("DELETE FROM revenue_audit_events WHERE action=?", (fees.ACTION,))
            self.db.commit()

    def test_invalid_amount_on_authority_page_does_not_abort_other_sources(self):
        direct_url = "https://official.test/private"
        def fetch(url):
            if url == VIC:
                return VIC_TEXT.replace("$17,000", "$100,000,000,000")
            return "2027 International Student Fees Year Level Year 12 Annual Tuition Fee $42,000"

        with patch("business_changes.revenue.publish_revenue_receipt"):
            results = fees.refresh(self.repo, today=TODAY, sources={4: direct_url}, fetch=fetch, actor=1,
                                   simulation=True, authority_schools={"VIC": {1, 2, 3}})
        self.assertEqual({row["school_id"]: row["status"] for row in results},
                         {1: "fetch_failed", 2: "fetch_failed", 3: "fetch_failed", 4: "updated"})

    def test_school_landing_cannot_supply_another_private_school(self):
        from revenue.k12_school_fee_discovery import PENINSULA

        fetched = []
        def fetch(url):
            fetched.append(url)
            return "2027 International Student Fees Year Level Year 12 Annual Tuition Fee $42,000"

        with patch("business_changes.revenue.publish_revenue_receipt"):
            self.assertEqual(fees.refresh(self.repo, today=TODAY, sources={4: PENINSULA}, fetch=fetch,
                                          actor=1, simulation=True), [])
            self.assertEqual(fetched, [])
            self.db.execute("UPDATE schools SET school_name='The Peninsula School' WHERE id=4")
            self.db.commit()
            self.assertEqual(fees.refresh(self.repo, today=TODAY, sources={4: PENINSULA}, fetch=fetch,
                                          actor=1, simulation=True)[0]["status"], "updated")
        self.assertEqual(fetched, [PENINSULA])

    def test_missing_source_is_visible_and_preserves_manual_fee(self):
        self.run_refresh(lambda _url: VIC_TEXT)
        pending = fees.pending_fee_sources(self.db, today=TODAY, simulation=True)
        self.assertEqual({row["school_id"]: row["status"] for row in pending},
                         {4:"missing_source",5:"missing_source",6:"missing_source",7:"missing_source"})
        self.assertEqual(self.db.execute("SELECT amount FROM school_fees WHERE source_name='manual'").fetchone()[0],
                         "15000.00")

    def test_failed_fetch_retries_next_week_and_resolves_notice(self):
        def failed(_url):
            raise OSError("network")
        self.assertEqual({row["status"] for row in self.run_refresh(failed)}, {"fetch_failed"})
        self.assertEqual(self.run_refresh(lambda _url: VIC_TEXT), [])
        next_week = date(2026,12,15)
        self.run_refresh(lambda _url: VIC_TEXT, next_week)
        self.assertEqual({row["school_id"] for row in fees.pending_fee_sources(
                          self.db,today=next_week, simulation=True)}, {4,5,6,7})


class WorkerFixtureTests(unittest.TestCase):
    def directory(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory

        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        return Path(directory.name)

    def test_authority_fixture_is_read_once_per_source_and_separate_from_direct_fixtures(self):
        from tools.runtime_k12_fee_refresh import staging_fee_fetch

        root = self.directory()
        (root / "authority-VIC.txt").write_text(VIC_TEXT, encoding="utf-8")
        (root / "1.txt").write_text("School's separate tuition fixture", encoding="utf-8")
        fetch = staging_fee_fetch(root, {1: "https://official.test/school"}, {"VIC": {1, 2}})
        self.assertEqual(fetch(VIC), VIC_TEXT)
        self.assertEqual(fetch("https://official.test/school"), "School's separate tuition fixture")

    def test_shared_direct_url_uses_available_fixture_and_rejects_conflicting_fixtures(self):
        from tools.runtime_k12_fee_refresh import staging_fee_fetch

        root = self.directory()
        (root / "1.txt").write_text("Official document", encoding="utf-8")
        url = "https://official.test/shared"
        fetch = staging_fee_fetch(root, {1: url, 2: url}, {})
        self.assertEqual(fetch(url), "Official document")
        (root / "2.txt").write_text("Conflicting document", encoding="utf-8")
        with self.assertRaises(ValueError):
            fetch(url)

    def test_config_rejects_unknown_authority_and_school_ids(self):
        from tools.runtime_k12_fee_refresh import configured_authority_schools

        self.assertEqual(configured_authority_schools({"VIC": [1, 2]}), {"VIC": {1, 2}})
        for settings in ({"VIC": [True]}, {"VIC": [0]}, {"VIC": [1, 1]}, {"ACT": [1]}, {"VIC": "1"}):
            with self.subTest(settings=settings), self.assertRaises(ValueError):
                configured_authority_schools(settings)
