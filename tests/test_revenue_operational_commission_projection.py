from __future__ import annotations

import json
import unittest

from revenue.ai import ContractSuggestion, ManualContractSuggestionProvider
from revenue.operational_orchestrator import RevenueOperationalOrchestrator
from revenue.repository import RevenueRepository, new_uid
from revenue.services import RevenueService
from tests.revenue_test_support import RevenueDatabaseFixture


class RevenueOperationalCommissionProjectionTests(RevenueDatabaseFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        with self.connect() as connection:
            connection.executescript("""
                ALTER TABLE application_cycles ADD COLUMN sequence_no INTEGER DEFAULT 1;
                ALTER TABLE application_cycles ADD COLUMN parent_form_token TEXT;
                ALTER TABLE students ADD COLUMN source_token TEXT DEFAULT 'manual';
                ALTER TABLE students ADD COLUMN form_data_json TEXT DEFAULT '{"manual_application_intent":"initial"}';
                CREATE TABLE parent_form_tokens(token TEXT, student_id TEXT, intake_type TEXT);
            """)
            for table, definitions in (
                ("offer_received_events", ("student_id TEXT", "source_kind TEXT", "school_id INTEGER", "school_name_snapshot TEXT", "received_at TEXT")),
                ("cycle_final_acceptances", ("student_id TEXT", "school_id INTEGER", "school_name_snapshot TEXT", "acceptance_status TEXT", "updated_at TEXT")),
                ("coe_oshc", ("student_id TEXT", "coe_provider TEXT", "coe_course TEXT", "coe_start_date TEXT", "file_path TEXT", "letter_language_course_name TEXT", "letter_main_course_name TEXT", "created_at TEXT")),
            ):
                for definition in definitions:
                    connection.execute(f'ALTER TABLE "{table}" ADD COLUMN {definition}')

    def test_offer_is_projection_only_and_acceptance_missing_entity_is_attention(self):
        with self.connect() as connection:
            self._seed_authorities(connection)
            orchestrator = RevenueOperationalOrchestrator(connection, 1, "Admin")
            offer = orchestrator.offer_received(200)
            self.assertEqual("projection_only", offer["projection_status"])
            self.assertEqual(0, connection.execute(
                "SELECT COUNT(*) FROM revenue_enrolment_components"
            ).fetchone()[0])

            result = orchestrator.final_acceptance_selected(201)
            self.assertEqual("NEEDS_ATTENTION", result["commission_status"])
            self.assertEqual("missing_revenue_entity", result["reason"])
            self.assertEqual(1, connection.execute(
                "SELECT COUNT(*) FROM revenue_enrolment_components"
            ).fetchone()[0])
            self.assertEqual(("missing_revenue_entity", "open"), tuple(connection.execute(
                "SELECT exception_code,status FROM revenue_exceptions"
            ).fetchone()))

    def test_final_acceptance_materializes_line_after_tuition_and_rule_exist(self):
        with self.connect() as connection:
            self._seed_authorities(connection)
            orchestrator = RevenueOperationalOrchestrator(connection, 1, "Admin")
            self._setup_school_rule(connection)
            first = orchestrator.final_acceptance_selected(201)
            self.assertEqual("missing_structured_tuition", first["reason"])
            component = connection.execute(
                "SELECT uid FROM revenue_enrolment_components"
            ).fetchone()[0]
            orchestrator.tuition_confirmed(
                component, "2027", "tuition", 1_000_000, "official", "offer:200"
            )
            result = orchestrator.final_acceptance_selected(201)
            replay = orchestrator.final_acceptance_selected(201)
            self.assertEqual("PROJECTED", result["commission_status"])
            self.assertEqual(result, replay)
            self.assertEqual(110_000, result["commission_line"]["gross_cents"])
            self.assertEqual(1, connection.execute(
                "SELECT COUNT(*) FROM revenue_commission_lines"
            ).fetchone()[0])

    def test_onshore_transfer_has_zero_commission_with_explicit_reason(self):
        with self.connect() as connection:
            self._seed_authorities(connection)
            connection.execute(
                "UPDATE application_cycles SET cycle_type='transfer' WHERE id=100"
            )
            orchestrator = RevenueOperationalOrchestrator(connection, 1, "Admin")
            self._setup_school_rule(connection)
            result = orchestrator.final_acceptance_selected(201)
            self.assertEqual("PROJECTED_ZERO", result["commission_status"])
            self.assertEqual("onshore_transfer", result["reason"])
            self.assertEqual(0, result["commission_line"]["gross_cents"])

    def test_legacy_first_round_transfer_uses_existing_zero_projection_idempotently(self):
        with self.connect() as connection:
            self._seed_authorities(connection)
            self._setup_school_rule(connection)
            connection.execute('UPDATE students SET form_data_json=?', (json.dumps({"manual_application_intent": "transfer"}),))
            service = RevenueOperationalOrchestrator(connection, 1, "Admin")

            first = service.final_acceptance_selected(201)
            second = service.final_acceptance_selected(201)
            alternate = service.project_component_commission(first["component"]["uid"], 10, "test-replay")

            self.assertEqual(first, second)
            self.assertEqual(first["commission_line"], alternate["commission_line"])
            self.assertEqual("PROJECTED_ZERO", first["commission_status"])
            self.assertEqual(0, first["commission_line"]["gross_cents"])
            self.assertEqual("initial", connection.execute("SELECT cycle_type FROM application_cycles").fetchone()[0])
            self.assertEqual(1, connection.execute("SELECT count(*) FROM revenue_commission_lines").fetchone()[0])

    def test_unproven_and_conflicting_rounds_hold_both_projection_paths(self):
        for scenario in ("later", "conflict", "wrong_owner", "missing"):
            with self.subTest(scenario=scenario), self.connect() as connection:
                connection.execute("SAVEPOINT case_fixture")
                self._seed_authorities(connection)
                self._setup_school_rule(connection)
                connection.execute('UPDATE students SET form_data_json=?', (json.dumps({"manual_application_intent": "transfer"}),))
                if scenario == "later":
                    connection.execute("UPDATE application_cycles SET sequence_no=2")
                elif scenario in ("conflict", "wrong_owner"):
                    connection.execute("UPDATE application_cycles SET parent_form_token='example'")
                    connection.execute("INSERT INTO parent_form_tokens VALUES('example',?,'ordinary_new_application')",
                                       ("S-REVENUE" if scenario == "conflict" else "OTHER",))
                else:
                    connection.execute("UPDATE students SET form_data_json='{}'")
                service = RevenueOperationalOrchestrator(connection, 1, "Admin")
                result = service.final_acceptance_selected(201)
                self.assertEqual("school_commission_round_review_required", result["reason"])
                component = result["component"]
                service.tuition_confirmed(component["uid"], "2027", "tuition", 1_000_000, "official", "offer:200")
                alternate = service.project_component_commission(component["uid"], 10, scenario)
                self.assertEqual(result["reason"], alternate["reason"])
                self.assertEqual(0, connection.execute("SELECT count(*) FROM revenue_commission_lines").fetchone()[0])
                self.assertEqual([("school_commission_round_review_required", "open")],
                    [tuple(row) for row in connection.execute("SELECT exception_code,status FROM revenue_exceptions")])
                connection.execute("ROLLBACK TO case_fixture")
                connection.execute("RELEASE case_fixture")

    def test_existing_nonzero_commission_is_not_relabeled_or_recalculated(self):
        with self.connect() as connection:
            self._seed_authorities(connection)
            self._setup_school_rule(connection)
            service = RevenueOperationalOrchestrator(connection, 1, "Admin")
            component = service.final_acceptance_selected(201)["component"]
            service.tuition_confirmed(component["uid"], "2027", "tuition", 1_000_000, "official", "offer:200")
            original = service.final_acceptance_selected(201)
            line = original["commission_line"]
            self.assertEqual(110_000, line["gross_cents"])

            connection.execute('UPDATE students SET form_data_json=?', (json.dumps({"manual_application_intent": "transfer"}),))
            replay = service.final_acceptance_selected(201)

            self.assertEqual("PROJECTED", replay["commission_status"])
            self.assertEqual(line, replay["commission_line"])
            self.assertEqual(1, connection.execute("SELECT count(*) FROM revenue_commission_lines").fetchone()[0])

    def test_coe_links_context_but_never_confirms_commencement(self):
        with self.connect() as connection:
            self._seed_authorities(connection)
            orchestrator = RevenueOperationalOrchestrator(connection, 1, "Admin")
            orchestrator.final_acceptance_selected(201)
            result = orchestrator.coe_changed(202)
            component = connection.execute(
                "SELECT coe_oshc_id FROM revenue_enrolment_components"
            ).fetchone()[0]
            self.assertEqual(202, component)
            self.assertEqual("context_linked", result["coe_status"])
            self.assertEqual(0, connection.execute(
                "SELECT COUNT(*) FROM revenue_commencement_facts"
            ).fetchone()[0])

    def test_admin_commencement_confirmation_is_versioned_and_reports_readiness(self):
        with self.connect() as connection:
            self._seed_authorities(connection)
            orchestrator = RevenueOperationalOrchestrator(connection, 1, "Admin")
            orchestrator.final_acceptance_selected(201)
            component = connection.execute(
                "SELECT uid FROM revenue_enrolment_components"
            ).fetchone()[0]
            first = orchestrator.actual_commencement_confirmed(
                component, "2027-02-01", None
            )
            second = orchestrator.actual_commencement_confirmed(
                component, "2027-02-02", None
            )
            self.assertEqual("confirmed", first["commencement"]["status"])
            self.assertEqual("confirmed", second["commencement"]["status"])
            self.assertEqual(1, connection.execute(
                "SELECT COUNT(*) FROM revenue_commencement_facts WHERE status='confirmed'"
            ).fetchone()[0])
            self.assertEqual(1, connection.execute(
                "SELECT COUNT(*) FROM revenue_commencement_facts WHERE status='superseded'"
            ).fetchone()[0])

    def test_language_and_main_are_independent_components_tuition_and_lines(self):
        with self.connect() as connection:
            self._seed_authorities(connection)
            connection.execute(
                """UPDATE coe_oshc SET letter_language_course_name='English Centre',
                          letter_main_course_name='Commission School' WHERE id=202"""
            )
            orchestrator = RevenueOperationalOrchestrator(connection, 1, "Admin")
            self._setup_school_rule(connection)
            orchestrator.final_acceptance_selected(201)
            result = orchestrator.coe_changed(202)
            self.assertEqual("package_context_linked", result["coe_status"])
            components = connection.execute(
                "SELECT uid,source_kind FROM revenue_enrolment_components ORDER BY id"
            ).fetchall()
            self.assertEqual(["final_acceptance", "coe_language"], [row[1] for row in components])
            for index, component in enumerate(components, start=1):
                orchestrator.tuition_confirmed(
                    component[0], "2027", "tuition", index * 500_000,
                    "official", f"offer:{200 + index}",
                )
                projected = orchestrator.project_component_commission(
                    component[0], 10, f"package:{index}"
                )
                self.assertEqual("PROJECTED", projected["commission_status"])
            self.assertEqual(2, connection.execute(
                "SELECT COUNT(*) FROM revenue_commission_lines"
            ).fetchone()[0])

    def _seed_authorities(self, connection):
        self.seed_component_authorities(connection)
        connection.execute(
            """UPDATE offer_received_events SET student_id='S-REVENUE',source_kind='private',
                      school_id=10,school_name_snapshot='Commission School',
                      received_at='2026-08-30T00:00:00Z' WHERE id=200"""
        )
        connection.execute(
            """UPDATE cycle_final_acceptances SET student_id='S-REVENUE',school_id=10,
                      school_name_snapshot='Commission School',acceptance_status='active',
                      updated_at='2026-08-30T00:00:00Z' WHERE id=201"""
        )
        connection.execute(
            """UPDATE coe_oshc SET student_id='S-REVENUE',coe_provider='Commission School',
                      coe_course='Year 10',coe_start_date='2027-02-01',
                      created_at='2026-08-30T00:00:00Z' WHERE id=202"""
        )

    def _setup_school_rule(self, connection):
        service = RevenueService(RevenueRepository(connection))
        entity = service.create_revenue_entity("school", "Commission School", 1, "entity")
        connection.execute(
            """INSERT INTO revenue_entity_provider_links(
                 uid,revenue_entity_id,school_id,effective_from,created_at
               ) VALUES(?,?,10,'2026-01-01','2026-08-30T00:00:00Z')""",
            (new_uid("entity-link"), entity["id"]),
        )
        document = service.register_document(
            "commission_contract", "/isolated/school.pdf", "3" * 64,
            "application/pdf", 100, "upload", 1, "document",
        )
        contract = service.create_contract_version(
            entity["uid"], document["uid"], "direct_commission", "2026-01-01",
            1, "Admin", "contract",
        )
        parse = service.create_parse_run(
            contract["uid"], ManualContractSuggestionProvider([
                ContractSuggestion("commission_rate_basis_points", "1000", 1, "1", "10%", 10000)
            ]), 1, "Admin", "parse",
        )
        service.review_extraction(parse["extractions"][0]["uid"], "1000", True, 1, "Admin", "review")
        service.activate_contract_version(contract["uid"], 1, "Admin", "activate")
        service.activate_commission_rule(
            contract["uid"], {
                "fee_components": ["tuition"],
                "instalments": [{"instalment_no": 1, "academic_period": "2027", "rate_basis_points": 1000}],
            }, 1, "Admin", "rule",
        )


if __name__ == "__main__":
    unittest.main()
