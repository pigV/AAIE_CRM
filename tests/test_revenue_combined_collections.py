"""Record the unpaid fragment of one confirmed CNY client transfer."""

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import sqlite3
import threading
import unittest

from revenue.client_payments import ClientPaymentService
from revenue.repository import RevenueRepository
from tests.revenue_test_support import RevenueDatabaseFixture
from tests import test_revenue_client_payment_v1 as payment_tests


MIGRATION = Path(__file__).resolve().parents[1] / "migrations"
COLLECTION_MIGRATION = "20261210_065_revenue_combined_collections"


class RevenueCombinedCollectionTests(RevenueDatabaseFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.db = self.connection = self.connect()
        self.service = ClientPaymentService(RevenueRepository(self.db))
        payment_tests.RevenueClientPaymentV1Tests._seed_fee(self)
        payment_tests.RevenueClientPaymentV1Tests._seed_payment_methods(self)
        self.db.executescript("""
            ALTER TABLE visa_cases ADD COLUMN student_id TEXT;
            ALTER TABLE visa_cases ADD COLUMN applicant_name TEXT;
            ALTER TABLE visa_cases ADD COLUMN case_type TEXT;
            ALTER TABLE visa_cases ADD COLUMN archived_at TEXT;
            INSERT INTO visa_cases VALUES(77,100,'S-REVENUE','Guardian Example','590 Guardian Visa',NULL);
            INSERT INTO revenue_documents
              (id,uid,document_kind,storage_path,sha256,mime_type,size_bytes,source_kind,created_by,created_at)
            VALUES(1,'alipay-proof','client_payment_evidence','synthetic.pdf',
               printf('%064d',1),'application/pdf',50,'upload',1,'2026-12-10');
        """)
        for name in ("20261125_056_visa_payment_authority", "20261125_057_visa_allocation_recheck"):
            self.db.executescript((MIGRATION / f"{name}.sql").read_text())
        snapshot = {"items": [{
            "visa_case_id": 77, "application_cycle_id": 100, "milestone_code": "guardian-590",
            "net_cents": 90_000, "gst_cents": 0,
        }]}
        self.db.execute(
            "INSERT INTO revenue_rule_snapshots VALUES(2,'snapshot-590','fee','visa-rule',?,?,1,'2026-12-10')",
            (json.dumps(snapshot), "b" * 64),
        )
        self.db.execute("""
            INSERT INTO revenue_fee_items
              (id,uid,commercial_case_id,billing_account_id,student_id,rule_snapshot_id,
               milestone_code,description,net_cents,gst_cents,gross_cents,currency_code,status,created_at)
            VALUES(2,'fee-590',1,1,'S-REVENUE',2,'guardian-590',
               'Guardian Visa',90000,0,90000,'AUD','unbilled','2026-12-10')
        """)
        self.db.commit()
        self.source = self.service.record_client_payment(
            fee_item_uid="fee-1", payment_method_code="alipay", actual_currency_code="CNY",
            actual_amount_cents=1_076_500, allocated_base_cents=240_000, received_date="2026-12-10",
            external_reference=None, evidence_document_uid="alipay-proof", actor_user_id=1,
            actor_role="Admin", actor_has_revenue_access=False, idempotency_key="original-payment",
        )

    def install(self):
        self.db.executescript((MIGRATION / f"{COLLECTION_MIGRATION}.sql").read_text())

    def record(self, service=None, **overrides):
        from revenue.combined_collections import record_combined_collection
        request = dict(
            source_payment_uid=self.source["uid"], fee_item_uid="fee-590", total_cents=1_479_400,
            allocated_base_cents=90_000, transaction_reference="ALIPAY-VERIFIED",
            actor_user_id=1, actor_role="Admin", actor_has_revenue_access=False,
            idempotency_key="combined-1", scoped_case_uid="case-1",
        )
        return record_combined_collection(service or self.service, **(request | overrides))

    def test_only_the_difference_is_posted_to_590_and_the_source_is_preserved(self):
        self.install()
        original = self.financial_rows()
        result = self.record()
        group = result["combined_collection"]
        supplement = result["supplementary_payment"]
        self.assertEqual((1_479_400, "ALIPAY-VERIFIED", 1),
                         (group["gross_original_cents"], group["transaction_reference"], group["confirmed_by"]))
        self.assertEqual((402_900, "CNY", "2026-12-10", 1), tuple(supplement["payment"][field] for field in
                         ("amount_cents", "currency_code", "received_date", "evidence_document_id")))
        self.assertEqual(("alipay", 90_000, 0, 2), tuple(supplement["allocation"][field] for field in
                         ("method_code_snapshot", "allocated_base_cents", "gst_cents", "fee_item_id")))
        self.assertEqual((self.source["payment"]["id"], supplement["payment"]["id"]),
                         (group["source_payment_id"], group["supplementary_payment_id"]))
        self.assertEqual((1_479_400, 330_000), tuple(self.db.execute("""
            SELECT SUM(p.amount_cents),SUM(a.allocated_base_cents)
              FROM revenue_payments p JOIN revenue_client_payment_allocations a ON a.payment_id=p.id
        """).fetchone()))
        self.assertEqual(original[0], self.financial_rows()[0][:1])
        self.assertEqual(original[1], self.financial_rows()[1][:1])
        self.assertEqual(original[2], self.financial_rows()[2])
        self.assertEqual(original[3], self.financial_rows()[3][:4])
        self.assertEqual(8, len(self.financial_rows()[3]))

    def financial_rows(self):
        return tuple(
            [tuple(row) for row in self.db.execute(f"SELECT * FROM {table} ORDER BY id")]
            for table in ("revenue_payments", "revenue_client_payment_allocations",
                          "revenue_documents", "revenue_ledger_entries")
        )

    def test_blank_reference_uses_the_original_evidence_without_inventing_a_reference(self):
        self.install()
        result = self.record(transaction_reference="  ")
        self.assertIsNone(result["combined_collection"]["transaction_reference"])
        self.assertIsNone(result["supplementary_payment"]["payment"]["external_reference"])
        self.assertEqual(1, result["supplementary_payment"]["payment"]["evidence_document_id"])
        self.assertEqual(1, self.db.execute("SELECT COUNT(*) FROM revenue_documents").fetchone()[0])

    def test_blank_reference_preserves_the_existing_original_reference(self):
        self.install()
        self.db.execute("UPDATE revenue_payments SET external_reference='EXISTING-REFERENCE' WHERE uid=?",
                        (self.source["uid"],))
        with self.assertRaises(ValueError):
            self.record()
        result = self.record(transaction_reference=None)
        self.assertEqual("EXISTING-REFERENCE", result["combined_collection"]["transaction_reference"])
        self.assertEqual("EXISTING-REFERENCE", result["supplementary_payment"]["payment"]["external_reference"])

    def test_replay_and_differing_requests_cannot_post_again(self):
        self.install()
        result = self.record()
        rows = self.financial_rows()
        self.assertEqual(result, self.record())
        for overrides in (
            {"total_cents": 1_479_401}, {"transaction_reference": "different-transaction"},
            {"idempotency_key": "fresh-key"}, {"idempotency_key": "fresh-key",
              "source_payment_uid": result["supplementary_payment"]["uid"]},
        ):
            with self.subTest(overrides=overrides), self.assertRaises(ValueError):
                self.record(**overrides)
        self.assertEqual(rows, self.financial_rows())
        self.assertEqual(1, self.db.execute("SELECT COUNT(*) FROM revenue_combined_collections").fetchone()[0])

    def test_ineligible_sources_and_wrong_target_are_rejected(self):
        self.install()
        before = self.financial_rows()
        for overrides in (
            {"scoped_case_uid": "wrong-case"}, {"fee_item_uid": "fee-1"},
            {"total_cents": 1_076_500},
            {"allocated_base_cents": 90_001}, {"actor_role": "Staff"},
        ):
            with self.subTest(overrides=overrides), self.assertRaises((ValueError, PermissionError)):
                self.record(**overrides)
        self.assertEqual(before, self.financial_rows())

        self.db.execute("""
            INSERT INTO revenue_billing_accounts
            VALUES(2,'account-2','individual','S-REVENUE','AUD','active',1,'2026-09-01')
        """)
        self.db.execute("UPDATE revenue_fee_items SET billing_account_id=2 WHERE id=2")
        with self.assertRaises(ValueError):
            self.record()
        self.db.execute("UPDATE revenue_fee_items SET billing_account_id=1 WHERE id=2")
        self.db.execute("UPDATE revenue_payments SET status='reversed' WHERE uid=?", (self.source["uid"],))
        with self.assertRaises(ValueError):
            self.record()
        self.db.execute("UPDATE revenue_payments SET status='confirmed', evidence_document_id=NULL WHERE uid=?",
                        (self.source["uid"],))
        with self.assertRaises(ValueError):
            self.record()
        self.db.execute("UPDATE revenue_payments SET evidence_document_id=1, currency_code='AUD' WHERE uid=?",
                        (self.source["uid"],))
        with self.assertRaises(ValueError):
            self.record()
        self.db.execute("UPDATE revenue_payments SET currency_code='CNY' WHERE uid=?", (self.source["uid"],))
        self.db.execute("""
            INSERT INTO revenue_refunds(uid,payment_uid,amount_cents,reason,status,created_at)
            VALUES('refund-1',?,100,'synthetic paid refund','paid','2026-12-11')
        """, (self.source["uid"],))
        with self.assertRaises(ValueError):
            self.record()
        self.assertEqual(before, self.financial_rows())

    def test_existing_transaction_reference_and_duplicate_proof_content_are_rejected(self):
        self.install()
        self.db.execute("""
            INSERT INTO revenue_documents
              (id,uid,document_kind,storage_path,sha256,mime_type,size_bytes,source_kind,created_by,created_at)
            SELECT 2,'same-proof-copy',document_kind,'second-path.pdf',sha256,mime_type,size_bytes,
                   source_kind,created_by,created_at FROM revenue_documents WHERE id=1
        """)
        self.db.execute("""
            INSERT INTO revenue_payments
              (uid,payment_direction,counterparty_kind,billing_account_id,payment_method_id,received_date,
               amount_cents,currency_code,status,external_reference,evidence_document_id,confirmed_by,confirmed_at)
            VALUES('another-payment','received','client',1,1,'2026-12-10',
              30000,'CNY','confirmed','alipay-verified',NULL,1,'2026-12-10')
        """)
        with self.assertRaises(ValueError):
            self.record()
        self.db.execute("UPDATE revenue_payments SET evidence_document_id=2 WHERE uid='another-payment'")
        before = self.financial_rows()
        with self.assertRaises(ValueError):
            self.record(transaction_reference=None)
        self.assertEqual(before, self.financial_rows())

    def test_migration_verification_and_rollback_preserve_grouped_evidence(self):
        self.install()
        check = MIGRATION / "checks" / f"{COLLECTION_MIGRATION}_forward_check.sql"
        rollback = MIGRATION / "rollback" / f"{COLLECTION_MIGRATION}_rollback.sql"
        self.assertEqual(1, self.db.execute(check.read_text()).fetchone()[0])
        before = self.financial_rows()
        self.db.executescript(rollback.read_text())
        self.assertEqual(0, self.db.execute(check.read_text()).fetchone()[0])
        self.assertEqual(before, self.financial_rows())
        self.install()
        self.record(transaction_reference=None)
        after = self.financial_rows()
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.executescript(rollback.read_text())
        self.assertEqual(1, self.db.execute("SELECT COUNT(*) FROM revenue_combined_collections").fetchone()[0])
        self.assertEqual(after, self.financial_rows())
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.execute("DELETE FROM revenue_combined_collections")

    def test_group_insert_failure_rolls_back_payment_allocation_ledger_and_audit(self):
        self.install()
        before = self.financial_rows()
        self.db.execute("""
            CREATE TEMP TRIGGER reject_group BEFORE INSERT ON revenue_combined_collections
            BEGIN SELECT RAISE(ABORT,'injected grouping failure'); END
        """)
        self.db.execute("BEGIN")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "injected grouping failure"):
            self.record()
        self.assertTrue(self.db.in_transaction)
        self.assertEqual(before, self.financial_rows())
        self.assertEqual(1, self.db.execute("SELECT COUNT(*) FROM revenue_idempotency_receipts").fetchone()[0])
        self.assertEqual(1, self.db.execute(
            "SELECT COUNT(*) FROM revenue_audit_events WHERE action='client_payment_recorded'"
        ).fetchone()[0])
        self.db.execute("DROP TRIGGER reject_group")
        self.assertEqual(402_900, self.record()["supplementary_payment"]["payment"]["amount_cents"])
        self.db.rollback()
        self.assertEqual(before, self.financial_rows())

    def test_concurrent_attempts_create_one_supplement(self):
        self.install()
        start = threading.Barrier(2)

        def record(key):
            from contextlib import closing
            with closing(sqlite3.connect(self.database_path)) as connection:
                service = ClientPaymentService(RevenueRepository(connection))
                start.wait(timeout=5)
                try:
                    return self.record(service, idempotency_key=key)["uid"]
                except ValueError:
                    return None

        with ThreadPoolExecutor(max_workers=2) as executor:
            outcomes = list(executor.map(record, ("one", "two")))
        self.assertEqual(1, sum(outcome is not None for outcome in outcomes))
        self.assertEqual(2, len(self.financial_rows()[0]))
