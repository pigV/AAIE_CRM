from datetime import datetime, timezone
from pathlib import Path
import unittest

from database import Database
from parent_form_repository import ParentFormRepository
from parent_form_service import (
    ParentFormIntakeCorrectionBlocked, ParentFormIntakeTypeInvalid,
    ParentFormService, ParentFormStudentCategoryInvalid,
)
from revenue.client_fee_rules import FeeRuleAuthorityService
from revenue.operational_integration import resume_student_category_revenue
from revenue.operational_orchestrator import RevenueOperationalOrchestrator
from revenue.repository import RevenueRepository
from revenue.school_commission_ownership import school_commission_claim_block
import student_category
from tests.revenue_test_support import RevenueDatabaseFixture

MIGRATION = Path(__file__).resolve().parents[1] / "migrations/20261223_077_parent_form_student_category.sql"
STAMP = "2026-12-23T09:00:00+00:00"
STUDENT = "S-REVENUE"


class ParentFormStudentCategoryTests(RevenueDatabaseFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.connection = self.connect()
        self.connection.executescript("""
            ALTER TABLE students ADD COLUMN source_token TEXT;
            ALTER TABLE students ADD COLUMN form_data_json TEXT;
            ALTER TABLE application_cycles ADD COLUMN parent_form_token TEXT;
            ALTER TABLE application_cycles ADD COLUMN outcome TEXT;
            ALTER TABLE contracts ADD COLUMN contract_type TEXT;
            ALTER TABLE contracts ADD COLUMN deleted_at TEXT;
            ALTER TABLE contracts ADD COLUMN voided_at TEXT;
            ALTER TABLE contracts ADD COLUMN superseded_by_contract_id INTEGER;
            ALTER TABLE contracts ADD COLUMN consulting_and_visa_service_fee TEXT;
            ALTER TABLE contracts ADD COLUMN discount_amount TEXT;
            ALTER TABLE contracts ADD COLUMN final_fee_amount TEXT;
            ALTER TABLE contracts ADD COLUMN service_fee_currency TEXT;
            ALTER TABLE cycle_final_acceptances ADD COLUMN student_id TEXT;
            ALTER TABLE cycle_final_acceptances ADD COLUMN acceptance_status TEXT DEFAULT 'active';
            ALTER TABLE visa_cases ADD COLUMN student_id TEXT;
            ALTER TABLE visa_cases ADD COLUMN archived_at TEXT;
            CREATE TABLE parent_form_tokens (
                token TEXT PRIMARY KEY, consultant_id INTEGER, student_hint TEXT,
                expires_at TEXT, student_id TEXT, created_by INTEGER, created_at TEXT,
                submitted_at TEXT, invalidated_at TEXT, intake_type TEXT
            );
        """)
        self.connection.executescript(MIGRATION.read_text())
        self.connection.commit()
        database = Database(self.database_path)
        tokens = iter(("first", "second", "third", "fourth"))
        self.links = ParentFormService(
            ParentFormRepository(database),
            clock=lambda: datetime(2026, 12, 23, tzinfo=timezone.utc),
            token_factory=lambda: next(tokens),
            encrypt=lambda data: data,
            decrypt=lambda data: data,
        )

    def submit(self, category, visa_status, *, intake_type=None):
        link = self.links.create_link(
            1, "Synthetic Student", 1, intake_type=intake_type, student_category=category,
        )
        connection = self.connection
        connection.execute("UPDATE students SET source_token=? WHERE student_id=?", (link.token, STUDENT))
        connection.execute("UPDATE application_cycles SET parent_form_token=? WHERE id=100", (link.token,))
        connection.execute(
            "UPDATE parent_form_tokens SET student_id=?,submitted_at=? WHERE token=?",
            (STUDENT, STAMP, link.token),
        )
        student_category.record_parent_submission(connection, link.token, visa_status)
        return link

    def add_contract(self, *, public_account=False):
        self.connection.execute(
            """INSERT INTO contracts(
                id,student_id,application_cycle_id,contract_type,contract_status,contract_date,fully_executed_at,
                consulting_and_visa_service_fee,discount_amount,final_fee_amount,service_fee_currency
            ) VALUES(70,?,100,'LocalStudentApplicationContract','FullyExecuted',?,?, '2400','0',?,?)""",
            (STUDENT, STAMP[:10], STAMP, "2640" if public_account else "2400",
             "澳洲公户" if public_account else "现金"),
        )

    def test_required_category_and_international_intake_type(self):
        with self.assertRaises(ParentFormStudentCategoryInvalid):
            self.links.create_link(1, "Missing category", 1, student_category="")
        with self.assertRaises(ParentFormIntakeTypeInvalid):
            self.links.create_link(1, "Missing intent", 1, student_category="international")
        for value in ("ordinary_new_application", "new_student_transfer", "new_student_progression"):
            link = self.links.create_link(1, value, 1, student_category="international", intake_type=value)
            self.assertEqual(value, link.intake_type)

    def test_local_link_uses_ordinary_filing_and_regeneration_keeps_category(self):
        first = self.links.create_link(
            1, "Local", 1, student_category="local", intake_type="new_student_transfer",
        )
        self.assertEqual("ordinary_new_application", first.intake_type)
        second = self.links.regenerate_link(first.token, 1, intake_type="new_student_progression")
        category = self.connection.execute(
            "SELECT selected_category FROM parent_form_student_categories WHERE token=?", (second.token,),
        ).fetchone()
        self.assertEqual("local", category[0])
        self.assertEqual(first.intake_type, second.intake_type)
        with self.assertRaises(ParentFormIntakeCorrectionBlocked):
            self.links.correct_intake_type(second.token, "new_student_transfer", changed_by=1)

    def test_local_signed_fee_has_applicable_gst_and_no_commission(self):
        self.submit("local", "澳洲公民")
        self.add_contract(public_account=True)
        self.seed_component_authorities(self.connection)
        self.connection.execute("UPDATE cycle_final_acceptances SET student_id=? WHERE id=201", (STUDENT,))
        orchestrator = RevenueOperationalOrchestrator(self.connection, 1, "Admin")
        fee = orchestrator.contract_fully_executed(70)["fee_items"][0]
        self.assertEqual((240000, 24000, 264000), tuple(fee[key] for key in ("net_cents", "gst_cents", "gross_cents")))
        self.assertEqual(fee["uid"], orchestrator.contract_fully_executed(70)["fee_items"][0]["uid"])
        self.assertEqual("local_student_no_commission", orchestrator.final_acceptance_selected(201)["reason"])
        self.assertEqual(0, self.connection.execute("SELECT count(*) FROM revenue_commission_lines").fetchone()[0])
        self.assertEqual(student_category.LOCAL_COMMISSION_MESSAGE,
                         school_commission_claim_block(self.connection, 100, STUDENT))

    def test_disagreement_allows_submission_then_releases_fee_after_review(self):
        link = self.submit("international", "澳洲PR", intake_type="ordinary_new_application")
        self.add_contract()
        self.connection.execute(
            "UPDATE revenue_module_state SET status='active',cutover_at='2026-08-29' WHERE id=1"
        )
        self.seed_component_authorities(self.connection)
        self.connection.execute("UPDATE cycle_final_acceptances SET student_id=? WHERE id=201", (STUDENT,))
        orchestrator = RevenueOperationalOrchestrator(self.connection, 1, "Admin")
        self.assertEqual("HELD", orchestrator.contract_fully_executed(70)["fee_status"])
        self.assertEqual("HELD", orchestrator.final_acceptance_selected(201)["commission_status"])
        self.assertEqual(0, self.connection.execute("SELECT count(*) FROM revenue_fee_items").fetchone()[0])
        self.assertEqual("review", student_category.category_for_student(self.connection, STUDENT))
        with self.assertRaises(ValueError):
            student_category.confirm_category(self.connection, STUDENT, "wrong", "local", 1, STAMP)
        self.assertTrue(student_category.confirm_category(self.connection, STUDENT, link.token, "local", 1, STAMP))
        resume_student_category_revenue(self.connection, STUDENT, link.token, 1, STAMP)
        resume_student_category_revenue(self.connection, STUDENT, link.token, 1, STAMP)
        fee, = self.connection.execute("SELECT net_cents,gst_cents FROM revenue_fee_items").fetchall()
        self.assertEqual((240000, 0), tuple(fee))
        self.assertEqual("local", student_category.category_for_student(self.connection, STUDENT))
        self.assertFalse(student_category.confirm_category(self.connection, STUDENT, link.token, "local", 1, STAMP))
        with self.assertRaises(ValueError):
            student_category.confirm_category(self.connection, STUDENT, link.token, "international", 1, STAMP)

    def test_local_student_keeps_standard_fee_for_later_transfer(self):
        from contract_generation_authority import _transfer_fee_provenance
        from revenue.transfer_pricing import resolve_transfer_base_fee
        from student_lifecycle.transfer_contract_authority import trusted_binding

        self.submit("local", "澳洲PR")
        source = {
            "id": 1, "student_id": STUDENT, "transfer_contract_id": 70,
            "source_classification": "aaie_existing", "rule_version": "fixture-rule",
            "application_cycle_id": 100,
        }
        resolved = resolve_transfer_base_fee(
            self.connection, student_id=STUDENT, transfer_contract_id=70,
            source_engagement_date=STAMP[:10], source_authority=source,
        )
        self.assertEqual(240000, resolved.net_cents)
        bound = _transfer_fee_provenance(trusted_binding(source, fee_policy=resolved.policy_code), STUDENT)
        self.assertEqual("2400.00", bound["standard_service_fee_ex_gst"])
        self.assertEqual("1200.00", _transfer_fee_provenance(trusted_binding(source), STUDENT)["standard_service_fee_ex_gst"])

    def test_confirmed_international_continues_existing_pricing(self):
        link = self.submit("local", "中国护照")
        self.add_contract()
        self.assertEqual("review", student_category.category_for_student(self.connection, STUDENT))
        student_category.confirm_category(self.connection, STUDENT, link.token, "international", 1, STAMP)
        FeeRuleAuthorityService(RevenueRepository(self.connection)).initialize_2026(
            actor_user_id=1, actor_role="Admin", idempotency_key="existing-international-pricing",
        )
        result = RevenueOperationalOrchestrator(self.connection, 1, "Admin").contract_fully_executed(70)
        self.assertEqual("k12-new", result["fee_policy"]["policy_code"])
        self.assertEqual(240000, result["fee_items"][0]["net_cents"])


if __name__ == "__main__":
    unittest.main()
