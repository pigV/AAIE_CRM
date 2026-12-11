from datetime import date
import json
from pathlib import Path
import unittest
from unittest import mock

from reporting_finance import load_finance_metrics
from tests import test_revenue_direct_commission
from tests.revenue_test_support import RevenueDatabaseFixture


class ReportingFinanceTests(RevenueDatabaseFixture, unittest.TestCase):
    def test_issued_claim_partial_receipts_and_remaining_instalment(self):
        with self.connect() as connection:
            setup = test_revenue_direct_commission.RevenueDirectCommissionTests._setup
            service, case, component, entity, contract = setup(self, connection)
            service.record_tuition(
                component["uid"], "2026", "tuition", 3_000_000, "official", 1, "tuition"
            )
            service.confirm_commencement(component["uid"], "2026-03-01", 1, "commencement")
            rule = service.activate_commission_rule(
                contract["uid"], {
                    "fee_components": ["tuition"],
                    "instalments": [{
                        "instalment_no": 1, "academic_period": "2026", "rate_basis_points": 1000,
                    }],
                },
                1, "Admin", "rule",
            )
            line = service.calculate_commission(
                case["uid"], component["uid"], entity["uid"], rule["uid"], 1, "Admin", "line"
            )
            claim = service.issue_claim(
                line["uid"], [{"instalment_no": 1, "claimed_cents": 200_000}],
                "2026-04-20", 1, "Admin", "claim",
            )
            invoice = service.issue_direct_commission_invoice(
                claim["uid"], 1, "Admin", "invoice", "2026-04-21",
            )
            for index, (day, amount) in enumerate((("2026-05-10", 120_000), ("2026-06-11", 80_000))):
                payment = connection.execute(
                    """INSERT INTO revenue_payments(
                           uid,payment_direction,counterparty_kind,revenue_entity_id,received_date,
                           amount_cents,allocated_cents,currency_code,status,confirmed_by,confirmed_at)
                       VALUES(?,'received','institution',?,?,?,?,'AUD','confirmed',1,?)""",
                    (f"payment-{index}", entity["id"], day, amount, amount, day),
                ).lastrowid
                connection.execute(
                    """INSERT INTO revenue_payment_allocations(
                           uid,payment_id,commission_line_id,invoice_line_id,allocated_cents,confirmed_by,confirmed_at)
                       VALUES(?,?,?,?,?,1,?)""",
                    (f"allocation-{index}", payment, line["id"] if index == 0 else None,
                     invoice["lines"][0]["id"] if index == 1 else None, amount, day),
                )
            before = connection.total_changes
            students = {"S-REVENUE": {}}
            rows = load_finance_metrics(connection, students, [], date(2026, 7, 1))
            actual = sorted((row["metric"], row["date"], row["amount_cents"]) for row in rows)
            self.assertEqual([
                ("commission_available", "2026-07-01", line["gross_cents"] - 200_000),
                ("commission_claimed", "2026-04-20", 200_000),
                ("commission_received", "2026-05-10", 120_000),
                ("commission_received", "2026-06-11", 80_000),
            ], actual)
            self.assertTrue(all(row["currency"] == "AUD" for row in rows))
            self.assertTrue(all(row["school_key"] for row in rows))
            self.assertEqual([], load_finance_metrics(connection, {}, [], date(2026, 7, 1)))
            self.assertEqual(before, connection.total_changes)

            with mock.patch("reporting_finance.ClaimEligibilityResolver.evaluate", side_effect=AssertionError):
                history = load_finance_metrics(
                    connection, students, [], date(2026, 7, 1), metric="commission_received",
                )
                self.assertEqual(2, len(history))
                self.assertTrue(all(row["metric"] == "commission_received" for row in history))
                guardian = load_finance_metrics(
                    connection, students, [], date(2026, 7, 1), metric="guardian_fees",
                )
                self.assertEqual([], guardian)

    def test_guardian_fee_uses_grant_date_and_excludes_cancelled_duplicate(self):
        with self.connect() as connection:
            from revenue.repository import RevenueRepository
            from revenue.services import RevenueService

            self.seed_component_authorities(connection)
            connection.execute("ALTER TABLE visa_cases ADD COLUMN student_id TEXT")
            connection.execute("UPDATE visa_cases SET student_id='S-REVENUE' WHERE id=203")
            service = RevenueService(RevenueRepository(connection))
            case = service.open_case(100, 1, "case")
            account = service.ensure_student_billing_account("S-REVENUE", 1, "account", "2026-02-01")
            item = {
                "visa_case_id": 203, "application_cycle_id": 100, "milestone_code": "guardian-590",
                "description": "Visa service fee", "net_cents": 90_000, "gst_cents": 0,
            }
            _, (fee,) = service.ensure_visa_fee(case["uid"], account["uid"], item, 1, "fee", "rule")
            connection.execute(
                """INSERT INTO revenue_fee_items(
                       uid,commercial_case_id,billing_account_id,student_id,rule_snapshot_id,
                       milestone_code,description,net_cents,gst_cents,gross_cents,status,created_at)
                   SELECT 'duplicate',commercial_case_id,billing_account_id,student_id,rule_snapshot_id,
                          milestone_code,description,net_cents,gst_cents,gross_cents,'cancelled','2026-02-04'
                     FROM revenue_fee_items WHERE id=?""", (fee["id"],),
            )
            connection.execute("UPDATE revenue_fee_items SET created_at='2026-02-03' WHERE id=?", (fee["id"],))
            guardian = {
                "metric": "guardian", "source_id": "203", "student_id": "S-REVENUE",
                "date": "2026-03-07", "school": "B School", "school_key": "b school",
                "stage": "secondary", "href": "/visa/case/203", "issue": "",
            }
            (row,) = load_finance_metrics(
                connection, {"S-REVENUE": {}}, [guardian, guardian], date(2026, 7, 1)
            )
            self.assertEqual(("2026-03-07", "AUD", 90_000), (row["date"], row["currency"], row["amount_cents"]))
            self.assertEqual(fee["uid"], row["source_id"])
            connection.execute("UPDATE revenue_fee_items SET status='unbilled' WHERE uid='duplicate'")
            (ambiguous,) = load_finance_metrics(
                connection, {"S-REVENUE": {}}, [guardian], date(2026, 7, 1)
            )
            self.assertIsNone(ambiguous["amount_cents"])
            self.assertIn("冲突", ambiguous["issue"])

    def test_formal_invoice_only_workflow_reports_claim_and_receipt(self):
        with self.connect() as connection:
            from revenue.invoice_templates import FORMAL_INVOICE_KIND
            from revenue.institution_commission_draft import DRAFT, INVOICE_ISSUED

            setup = test_revenue_direct_commission.RevenueDirectCommissionTests._setup
            service, _, component, entity, _ = setup(self, connection)
            document = service.register_document(
                FORMAL_INVOICE_KIND, "/isolated/institution-invoice.pdf", "4" * 64,
                "application/pdf", 200, "generated", 1, "invoice-doc",
            )
            repository = service.repository
            for simulated in (False, True):
                suffix = int(simulated)
                draft_uid, invoice_uid = f"draft-{suffix}", f"invoice-{suffix}"
                source_uid = f"institution-line-{suffix}"
                draft = {
                    "uid": draft_uid, "simulation": simulated,
                    "lines": [{"uid": source_uid, "component_uid": component["uid"],
                               "school_name": "B School"}],
                }
                repository.command(
                    idempotency_key=draft_uid, command_type=DRAFT, aggregate_type="institution_commission_draft",
                    payload=draft, actor_user_id=1, operation=lambda: draft,
                )
                invoice = connection.execute(
                    """INSERT INTO revenue_invoices(
                           uid,document_kind,invoice_number,revenue_entity_id,issue_date,currency_code,
                           net_cents,gst_cents,gross_cents,status,document_id,issued_by,issued_at,created_at)
                       VALUES(?,'direct_commission_invoice',?,?,'2026-04-28','AUD',
                              10000,1000,11000,'issued',?,1,'2026-04-28','2026-04-28')""",
                    (invoice_uid, invoice_uid, entity["id"], document["id"]),
                ).lastrowid
                invoice_line = connection.execute(
                    """INSERT INTO revenue_invoice_lines(
                           uid,invoice_id,source_kind,source_uid,student_id,description,
                           net_cents,gst_cents,gross_cents)
                       VALUES(?,?,'institution_draft_line',?,'S-REVENUE','有凭证的申领发票',10000,1000,11000)""",
                    (f"invoice-line-{suffix}", invoice, source_uid),
                ).lastrowid
                event = {"uid": invoice_uid, "draft_uid": draft_uid, "simulation": simulated}
                repository.command(
                    idempotency_key=invoice_uid, command_type=INVOICE_ISSUED, aggregate_type="invoice",
                    payload=event, actor_user_id=1, operation=lambda: event,
                )
                payment = connection.execute(
                    """INSERT INTO revenue_payments(
                           uid,payment_direction,counterparty_kind,revenue_entity_id,received_date,
                           amount_cents,allocated_cents,currency_code,status,confirmed_by,confirmed_at)
                       VALUES(?,'received','institution',?,'2026-05-12',11000,11000,
                              'AUD','confirmed',1,'2026-05-12')""",
                    (f"payment-{suffix}", entity["id"]),
                ).lastrowid
                connection.execute(
                    """INSERT INTO revenue_payment_allocations(
                           uid,payment_id,invoice_line_id,allocated_cents,confirmed_by,confirmed_at)
                       VALUES(?,?,?,11000,1,'2026-05-12')""",
                    (f"allocation-{suffix}", payment, invoice_line),
                )
            rows = load_finance_metrics(connection, {"S-REVENUE": {}}, [], date(2026, 7, 1))
            self.assertEqual(
                [("commission_claimed", "2026-04-28", 11000, "b school"),
                 ("commission_received", "2026-05-12", 11000, "b school")],
                sorted((row["metric"], row["date"], row["amount_cents"], row["school_key"]) for row in rows),
            )

    def test_single_student_rcti_preserves_each_receipt_date(self):
        with self.connect() as connection:
            setup = test_revenue_direct_commission.RevenueDirectCommissionTests._setup
            service, _, component, _, _ = setup(self, connection)
            migration = Path(__file__).resolve().parents[1] / "migrations/20261110_045_vic_rcti.sql"
            connection.executescript(migration.read_text(encoding="utf-8"))
            snapshot = service._rule_snapshot("commission", "vic", {"provider": "test fixture"}, 1)
            document = service.register_document(
                "vic_rcti", "/isolated/vic-rcti.pdf", "3" * 64,
                "application/pdf", 100, "upload", 1, "rcti-doc",
            )
            body = json.dumps({
                "gross_cents": 20_000,
                "comparison": {"lines": [{
                    "expected": {"component_uid": component["uid"]},
                    "actual": {"period": "2026", "gross_cents": 20_000},
                }]},
            })
            connection.execute(
                """INSERT INTO revenue_vic_rcti(
                       uid,contract_uid,simulation,pdf_id,pdf_sha,review_json,
                       confirmed_json,details_confirmed,created_at)
                   VALUES('rcti',?,0,?,?,'{}',?,1,'2026-04-30')""",
                (snapshot["uid"], document["id"], "3" * 64, body),
            )
            connection.execute(
                "INSERT INTO revenue_vic_rcti_student VALUES('rcti',0,?,'2026')", (component["uid"],)
            )
            for uid, day, cents in (("may", "2026-05-04", 7500), ("jun", "2026-06-02", 12500)):
                connection.execute(
                    "INSERT INTO revenue_vic_rcti_bank VALUES(?,'rcti',0,'account',?,?,?,1,?)",
                    (uid, uid, day, cents, day),
                )
            rows = load_finance_metrics(connection, {"S-REVENUE": {}}, [], date(2026, 7, 1))
            self.assertEqual(
                [("2026-05-04", 7500), ("2026-06-02", 12500)],
                [(row["date"], row["amount_cents"]) for row in rows],
            )

    def test_multi_student_rcti_keeps_unallocated_confirmed_cash_for_full_scope(self):
        with self.connect() as connection:
            setup = test_revenue_direct_commission.RevenueDirectCommissionTests._setup
            service, _, first, _, _ = setup(self, connection)
            connection.executescript("""
                INSERT INTO students VALUES('S-SECOND');
                INSERT INTO application_cycles VALUES(
                    101,'cycle-101','S-SECOND','initial','closed','school_education','2026-01-01'
                );
                INSERT INTO student_school_enrolments(id,application_cycle_id,school_id) VALUES(205,101,10);
            """)
            case = service.open_case(101, 1, "second-case")
            second = service.link_enrolment_component(
                case["uid"], "school", "school_enrolment", 205, 1, "second-component",
                school_enrolment_id=205,
            )
            migration = Path(__file__).resolve().parents[1] / "migrations/20261110_045_vic_rcti.sql"
            connection.executescript(migration.read_text(encoding="utf-8"))
            snapshot = service._rule_snapshot("commission", "vic", {"provider": "test fixture"}, 1)
            document = service.register_document(
                "vic_rcti", "/isolated/multi-rcti.pdf", "5" * 64,
                "application/pdf", 100, "upload", 1, "rcti-doc",
            )
            components = [(first["uid"], 20_000), (second["uid"], 10_000)]
            body = json.dumps({
                "gross_cents": 30_000,
                "comparison": {"lines": [
                    {"expected": {"component_uid": uid}, "actual": {"period": "2026", "gross_cents": amount}}
                    for uid, amount in components
                ]},
            })
            connection.execute(
                """INSERT INTO revenue_vic_rcti(
                       uid,contract_uid,simulation,pdf_id,pdf_sha,review_json,
                       confirmed_json,details_confirmed,created_at)
                   VALUES('rcti',?,0,?,?,'{}',?,1,'2026-04-30')""",
                (snapshot["uid"], document["id"], "5" * 64, body),
            )
            connection.executemany(
                "INSERT INTO revenue_vic_rcti_student VALUES('rcti',0,?,'2026')",
                [(uid,) for uid, _ in components],
            )
            for uid, day, cents in (("may", "2026-05-04", 7500), ("jun", "2026-06-02", 12500)):
                connection.execute(
                    "INSERT INTO revenue_vic_rcti_bank VALUES(?,'rcti',0,'account',?,?,?,1,?)",
                    (uid, uid, day, cents, day),
                )
            today = date(2026, 7, 1)
            rows = load_finance_metrics(connection, {"S-REVENUE": {}, "S-SECOND": {}}, [], today)
            self.assertEqual(
                [("2026-05-04", 7500, "", ""), ("2026-06-02", 12500, "", "")],
                [(row["date"], row["amount_cents"], row["student_id"], row["school"]) for row in rows],
            )
            self.assertTrue(all(row["issue"] for row in rows))
            connection.executescript("""
                ALTER TABLE schools ADD COLUMN school_name TEXT;
                UPDATE schools SET school_name='B School' WHERE id=10;
                INSERT INTO schools(id,school_name) VALUES(11,'C School');
            """)
            same_school = load_finance_metrics(connection, {"S-REVENUE": {}, "S-SECOND": {}}, [], today)
            self.assertEqual(
                [(7500, "", "b school"), (12500, "", "b school")],
                [(row["amount_cents"], row["student_id"], row["school_key"]) for row in same_school],
            )
            connection.execute("UPDATE student_school_enrolments SET school_id=11 WHERE id=205")
            mixed_schools = load_finance_metrics(connection, {"S-REVENUE": {}, "S-SECOND": {}}, [], today)
            self.assertEqual(
                [(7500, "", ""), (12500, "", "")],
                [(row["amount_cents"], row["student_id"], row["school_key"]) for row in mixed_schools],
            )
            restricted = load_finance_metrics(connection, {"S-REVENUE": {}}, [], today)
            self.assertTrue(restricted)
            self.assertTrue(all(row["amount_cents"] is None and row["student_id"] == "S-REVENUE"
                                for row in restricted))

    def test_granted_guardian_without_fee_is_pending(self):
        with self.connect() as connection:
            grant = {
                "metric": "guardian", "source_id": "203", "student_id": "S-REVENUE",
                "date": "2026-03-01", "school": "", "school_key": "", "stage": "",
                "status": "已下签", "href": "/visa/case/203", "issue": "",
            }
            rows = load_finance_metrics(
                connection, {"S-REVENUE": {}}, [grant, grant], date(2026, 7, 1)
            )
            self.assertEqual(1, len(rows))
            self.assertEqual(("guardian_fees", "2026-03-01"), (rows[0]["metric"], rows[0]["date"]))
            self.assertTrue(rows[0]["issue"])
            self.assertIsNone(rows[0]["amount_cents"])


if __name__ == "__main__":
    unittest.main()
