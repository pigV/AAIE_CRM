"""Single synchronous boundary from authoritative CRM events into Revenue."""

from __future__ import annotations

from revenue.access_policy import can_operate_revenue
from revenue import local_student_fee
import student_category

from dataclasses import asdict

from revenue.client_fee_rules import (
    ClientFeeRuleFacts,
    DatabaseClientFeeRuleResolver,
    MissingFeeRule,
)
from revenue.client_payments import ClientPaymentService
from revenue.operational_facts import RevenueOperationalFacts
from revenue.repository import RevenueRepository, new_uid
from revenue.services import RevenueService
from revenue.school_commission_ownership import REVIEW_MESSAGE, REVIEW_REQUIRED, school_commission_round

from revenue.visa_fee_policy import (
    SignedVisaPackageRequired, fully_executed_contracts, resolve_visa_fee, visa_fee_facts, visa_fee_description,
)


class RevenueOperationalOrchestrator:
    def __init__(
        self, connection, actor_user_id: int, actor_role: str,
        *, trusted_authoritative_event: bool = False,
        actor_has_revenue_access: bool = False,
    ):
        self.connection = connection
        self.actor_user_id = int(actor_user_id)
        self.actor_role = str(actor_role)
        self.trusted_authoritative_event = bool(trusted_authoritative_event)
        self.actor_has_revenue_access = bool(actor_has_revenue_access)
        self.repository = RevenueRepository(connection)
        self.service = RevenueService(self.repository)
        self.client_payments = ClientPaymentService(self.repository)
        self.facts = RevenueOperationalFacts(connection)
        self.client_fee_rules = DatabaseClientFeeRuleResolver(connection)

    def _require_admin(self):
        if self.actor_role != "Admin" and not self.trusted_authoritative_event:
            raise PermissionError("exact Admin role is required")

    def _require_operator(self):
        if (
            not can_operate_revenue(self.actor_role, self.actor_has_revenue_access)
            and not self.trusted_authoritative_event
        ):
            raise PermissionError("Revenue module access is required")

    def _case_for_cycle(self, cycle_id: int):
        return self.service.open_case(
            cycle_id, self.actor_user_id, f"revenue-open-case:{cycle_id}"
        )

    def _active_fully_executed_contracts(self, cycle_id: int):
        rows = self.connection.execute(
            "SELECT * FROM contracts WHERE application_cycle_id=? ORDER BY id",
            (cycle_id,),
        ).fetchall()
        return fully_executed_contracts(rows)

    def _record(self, event_name: str, authoritative_id: int, fact, cycle_id=None):
        self._require_admin()
        fact_payload = asdict(fact)
        version = str(fact_payload.get("version") or authoritative_id)
        idempotency_key = (
            f"revenue-operational:{event_name}:{int(authoritative_id)}:{version}"
        )
        payload = {
            "event_name": event_name,
            "authoritative_id": int(authoritative_id),
            "authoritative_version": version,
        }

        def operation():
            case = self._case_for_cycle(cycle_id) if cycle_id is not None else None
            return {
                "uid": case["uid"] if case else f"{event_name}:{authoritative_id}",
                "aggregate_uid": case["uid"] if case else f"{event_name}:{authoritative_id}",
                "operational_status": "recorded",
                "event": event_name,
                "authoritative_fact": fact_payload,
                "commercial_case_uid": case["uid"] if case else None,
            }

        return self.repository.command(
            idempotency_key=idempotency_key,
            command_type=f"revenue_operational_{event_name}",
            aggregate_type="commercial_case" if cycle_id is not None else event_name,
            payload=payload,
            actor_user_id=self.actor_user_id,
            operation=operation,
        )

    def cycle_materialized(self, application_cycle_id: int):
        self._require_admin()
        fact = self.facts.cycle(application_cycle_id)
        return self._record("cycle", fact.id, fact, fact.id)

    def contract_fully_executed(self, contract_id: int):
        self._require_admin()
        fact = self.facts.contract(contract_id)
        if not fact.fully_executed or not fact.fully_executed_at:
            raise ValueError("contract is not FullyExecuted")
        if fact.application_cycle_id is None:
            raise ValueError("FullyExecuted contract has no authoritative application cycle")
        is_transfer = (
            fact.contract_type == "TransferApplicationContract"
            and self.facts.cycle(fact.application_cycle_id).cycle_type == "transfer"
        )

        def operation():
            event = self._record("contract", fact.id, fact, fact.application_cycle_id)
            cycle = self.facts.cycle(fact.application_cycle_id)
            case = self.repository.require_by_uid(
                "revenue_commercial_cases", event["commercial_case_uid"]
            )
            category = student_category.category_for_student(self.connection, cycle.student_id, cycle.id)
            if category == "review":
                return {**event, "fee_status": "HELD", "reason": student_category.REVIEW_REASON, "fee_items": []}
            from revenue.historical_receipts import blocks_repricing
            if blocks_repricing(self.connection, cycle.id, "client_service"):
                return {**event, "fee_status":"HISTORICAL_REVIEW", "reason":"historical_collection_review", "fee_items":[]}
            legacy_transfer = False
            if is_transfer:
                import json
                from student_lifecycle.transfer_source_authority import (
                    SourceAuthorityError, resolve_for_contract, schema_ready,
                )
                definition = json.loads(case["classification_evidence_json"] or "{}")
                if definition.get("definition") == "existing_aaie_k12_v1":
                    has_ledger = self.connection.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_migrations'"
                    ).fetchone()
                    marker = has_ledger and self.connection.execute(
                        "SELECT applied_at FROM schema_migrations WHERE version='20260920_041'"
                    ).fetchone()
                    if marker:
                        old_cycle = bool(self.connection.execute(
                            """SELECT 1 FROM application_cycles WHERE id=?
                                 AND julianday(created_at)<julianday(?)""",
                            (cycle.id, marker[0]),
                        ).fetchone())
                        old_case = bool(self.connection.execute(
                            "SELECT 1 WHERE julianday(?)<julianday(?)",
                            (case["opened_at"], marker[0]),
                        ).fetchone())
                        contract_pre_cutover = self.connection.execute(
                            """SELECT 1 FROM contracts WHERE id=?
                                 AND generated_at IS NOT NULL AND fully_executed_at IS NOT NULL
                                 AND julianday(generated_at)<julianday(?)
                                 AND julianday(fully_executed_at)<julianday(?)""",
                            (fact.id, marker[0], marker[0]),
                        ).fetchone()
                        projected = self.connection.execute(
                            "SELECT 1 FROM transfer_cases WHERE case_id=?", (cycle.id,)
                        ).fetchone()
                        source_seen = self.connection.execute(
                            """SELECT 1 FROM transfer_source_authorities
                                 WHERE application_cycle_id=? OR transfer_contract_id IN
                                   (SELECT id FROM contracts WHERE application_cycle_id=?)""",
                            (cycle.id, cycle.id),
                        ).fetchone()
                        legacy_transfer = bool(old_cycle and contract_pre_cutover
                            and (old_case or definition.get("transfer_legacy_cutover") == "20260920_041")
                            and not projected and not source_seen)
                    else:
                        projection = self.connection.execute(
                            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='transfer_cases'"
                        ).fetchone()
                        legacy_transfer = not schema_ready(self.connection) and not projection
                    if not legacy_transfer:
                        raise SourceAuthorityError('Unverified historical Transfer case; HOLD')
                elif definition.get("definition") == "transfer-source-v1":
                    resolve_for_contract(self.connection, cycle.student_id, fact.id)
                else:
                    raise SourceAuthorityError('Unknown Transfer case source definition; HOLD')
            authoritative_contracts = self._active_fully_executed_contracts(
                fact.application_cycle_id
            )
            if len(authoritative_contracts) > 1:
                exception = self.open_exception(
                    "ambiguous_engagement_contract",
                    "commercial_case",
                    case["uid"],
                    "Multiple FullyExecuted contracts have no authoritative supersession.",
                )
                return {
                    **event,
                    "fee_status": "NEEDS_ATTENTION",
                    "reason": "ambiguous_engagement_contract",
                    "exception": exception,
                    "fee_items": [],
                }
            source_engagement_date = fact.contract_date or cycle.version[:10]
            gst_cents = 0
            try:
                if category == "local":
                    if not authoritative_contracts or authoritative_contracts[0]["id"] != fact.id:
                        raise MissingFeeRule("请核对本地生当前有效的双方签妥合同。")
                    if is_transfer and not legacy_transfer:
                        from revenue.transfer_pricing import resolve_transfer_base_fee
                        resolved = resolve_transfer_base_fee(
                            self.connection, student_id=cycle.student_id, transfer_contract_id=fact.id,
                            source_engagement_date=source_engagement_date,
                        )
                    else:
                        resolved = local_student_fee.rule(source_engagement_date)
                    gst_cents = local_student_fee.contract_gst(authoritative_contracts[0])
                elif is_transfer and not legacy_transfer:
                    from revenue.transfer_pricing import resolve_transfer_base_fee
                    resolved = resolve_transfer_base_fee(
                        self.connection, student_id=cycle.student_id,
                        transfer_contract_id=fact.id,
                        source_engagement_date=source_engagement_date,
                    )
                else:
                    facts = self._client_fee_facts_for_contract(cycle, case)
                    resolved = self.client_fee_rules.resolve(facts, source_engagement_date)
            except MissingFeeRule as exc:
                exception = self.open_exception(
                    "missing_fee_rule",
                    "commercial_case",
                    case["uid"],
                    str(exc),
                )
                return {
                    **event,
                    "fee_status": "NEEDS_ATTENTION",
                    "reason": "missing_fee_rule",
                    "exception": exception,
                    "fee_items": [],
                }
            decision = resolved.snapshot()
            account = self.service.ensure_student_billing_account(
                cycle.student_id, self.actor_user_id,
                f"revenue-billing-account:{cycle.student_id}",
                source_engagement_date,
            )
            item = {
                "milestone_code": resolved.milestone_code,
                "description": "本地生申请服务费" if category == "local" else "Client service fee",
                "net_cents": resolved.net_cents,
                "gst_cents": gst_cents,
                **resolved.snapshot(),
                "contract_id": fact.id,
                "application_cycle_id": cycle.id,
                "contract_fully_executed_at": fact.fully_executed_at,
            }
            fees = self.service.create_fee_items(
                case["uid"], account["uid"], [item], self.actor_user_id,
                f"revenue-fee:contract:{fact.id}:{resolved.rule_uid}",
                resolved.rule_uid,
            )
            contract_links = [
                self.client_payments.ensure_fee_item_contract_link(
                    fee["uid"],
                    actor_user_id=self.actor_user_id,
                    idempotency_key=f"revenue-fee-contract-link:{fee['uid']}:{fact.id}",
                )
                for fee in fees
            ]
            return {
                **event,
                "fee_status": "CREATED",
                "fee_policy": decision,
                "fee_items": fees,
                "contract_links": contract_links,
            }

        if is_transfer:
            # A hold is a temporary state and must not become a replayed fee result.
            with self.repository.fee_write_transaction():
                if student_category.category_for_student(
                    self.connection, fact.student_id, fact.application_cycle_id
                ) == "review":
                    return operation()
                return self._transfer_contract_fee_command(fact, operation)
        with self.repository.fee_write_transaction():
            return operation()

    def _transfer_contract_fee_command(self, fact, operation):
        return self.repository.command(
            idempotency_key=f"transfer-contract-fully-executed:{fact.id}",
            command_type="transfer_contract_fully_executed",
            aggregate_type="transfer_contract",
            payload={"contract_id": fact.id, "application_cycle_id": fact.application_cycle_id},
            actor_user_id=self.actor_user_id,
            operation=operation,
        )

    def visa_case_changed(self, visa_case_id: int):
        self._require_admin()
        fact = self.facts.visa_case(visa_case_id)
        visa = self.connection.execute("SELECT * FROM visa_cases WHERE id=?", (visa_case_id,)).fetchone()
        if "archived_at" in visa.keys() and visa["archived_at"]:
            return {"fee_status": "ARCHIVED", "visa_fee_cents": None, "fee_items": []}
        if fact.application_cycle_id is None:
            event = self._record("visa", fact.id, fact)
            return {**event, "visa_fee_cents": None, "fee_items": []}
        cycle = self.facts.cycle(fact.application_cycle_id)
        if fact.student_id != cycle.student_id:
            raise ValueError("签证案件和申请轮次的学生不一致。")
        event = self._record("visa", fact.id, fact, fact.application_cycle_id)
        case = self.repository.require_by_uid(
            "revenue_commercial_cases", event["commercial_case_uid"]
        )
        category = student_category.category_for_student(self.connection, cycle.student_id, cycle.id)
        if category in {"review", "local"}:
            return {**event, "fee_status": "HELD" if category == "review" else "NOT_APPLICABLE",
                    "reason": student_category.REVIEW_REASON if category == "review" else "local_student",
                    "visa_fee_cents": None, "fee_items": []}
        from revenue.historical_receipts import blocks_repricing
        from revenue.visa_fee_policy import visa_subclass
        service_kind = {"500": "student_visa", "590": "guardian_590", "600": "visitor_600"}.get(visa_subclass(dict(visa)))
        if service_kind and blocks_repricing(self.connection, cycle.id, service_kind, fact.id):
            return {**event, "fee_status":"HISTORICAL_REVIEW", "reason":"historical_collection_review", "visa_fee_cents":None, "fee_items":[]}
        if visa_subclass(dict(visa)) == "590":
            from revenue.parent_guardian_intake import bind_guardian_intake_fee
            bind_guardian_intake_fee(self.connection, cycle.student_id, cycle.id, fact.id,
                str(dict(visa).get("applicant_name") or dict(visa).get("main_applicant") or ""),
                actor_user_id=self.actor_user_id, occurred_at=fact.version)
        fee_facts = self._client_fee_facts_for_visa(cycle, case, visa)
        # A separately commissioned Visitor Visa is not part of the child's
        # school contract; its own case date selects the effective fee rule.
        authoritative_contracts = (
            [] if fee_facts.service_kind == "visitor_600" else
            self._active_fully_executed_contracts(fact.application_cycle_id)
        )
        if len(authoritative_contracts) > 1:
            exception = self.open_exception(
                "ambiguous_engagement_contract",
                "commercial_case",
                case["uid"],
                "Multiple FullyExecuted contracts have no authoritative supersession.",
            )
            return {
                **event,
                "fee_status": "NEEDS_ATTENTION",
                "reason": "ambiguous_engagement_contract",
                "exception": exception,
                "visa_fee_cents": None,
                "fee_items": [],
            }
        if authoritative_contracts:
            contract = authoritative_contracts[0]
            source_engagement_date = str(
                contract["contract_date"]
                or contract["fully_executed_at"]
                or cycle.version
            )[:10]
        else:
            source_engagement_date = str(fact.version or cycle.version)[:10]
        try:
            resolved = resolve_visa_fee(
                self.client_fee_rules, fee_facts, visa, authoritative_contracts,
                cycle.student_id, source_engagement_date,
            )
        except MissingFeeRule as exc:
            reason = "signed_visa_package_required" if isinstance(exc, SignedVisaPackageRequired) else "missing_fee_rule"
            exception = self.open_exception(reason, "commercial_case", case["uid"], str(exc))
            return {
                **event, "fee_status": "NEEDS_ATTENTION", "reason": reason,
                "exception": exception, "visa_fee_cents": None, "fee_items": [],
            }
        decision = resolved.snapshot()
        account = self.service.ensure_student_billing_account(
            cycle.student_id, self.actor_user_id,
            f"revenue-billing-account:{cycle.student_id}", cycle.version[:10],
        ) if resolved.net_cents is not None else None
        item = {
            "milestone_code": resolved.milestone_code,
            "description": visa_fee_description(visa),
            "net_cents": resolved.net_cents,
            "gst_cents": 0,
            **resolved.snapshot(),
            "visa_case_id": fact.id,
            "application_cycle_id": cycle.id,
        }
        fee_status, fees = self.service.ensure_visa_fee(
            case["uid"], account["uid"] if account else None, item, self.actor_user_id,
            f"revenue-fee:visa:{fact.id}:{resolved.rule_uid}", resolved.rule_uid,
        )
        if fee_status == "NEEDS_ATTENTION":
            exception = self.open_exception(
                "visa_fee_conflict", "commercial_case", case["uid"],
                f"签证案件 #{fact.id} 的收费有重复或金额不同，请核对现有收费。",
            )
            return {**event, "fee_status": fee_status, "reason": "visa_fee_conflict",
                    "exception": exception, "visa_fee_cents": None, "fee_items": []}
        return {
            **event,
            "fee_status": fee_status,
            "visa_fee_policy": decision,
            "visa_fee_cents": resolved.net_cents,
            "fee_items": fees,
        }

    def _client_fee_facts_for_contract(self, cycle, case) -> ClientFeeRuleFacts:
        he_category = None
        if cycle.education_stream == "higher_education":
            application_columns = {
                str(row[1])
                for row in self.connection.execute(
                    "PRAGMA table_info(higher_education_applications)"
                )
            }
            current_clause = (
                " AND COALESCE(is_current,1)=1" if "is_current" in application_columns else ""
            )
            applications = self.connection.execute(
                "SELECT * FROM higher_education_applications WHERE application_cycle_id=?"
                + current_clause
                + " ORDER BY id",
                (cycle.id,),
            ).fetchall()
            if len(applications) == 1:
                row = applications[0]
                course_type = (
                    str(row["course_type"] or "").strip().lower()
                    if "course_type" in row.keys()
                    else ""
                )
                if course_type:
                    he_category = (
                        "language_school"
                        if any(token in course_type for token in ("language", "elicos", "english"))
                        else "university_foundation"
                    )
        return ClientFeeRuleFacts(
            service_kind="base",
            education_stream=cycle.education_stream,
            cycle_type=cycle.cycle_type,
            existing_aaie_k12=bool(case["existing_aaie_k12"]),
            he_category=he_category,
            onshore=cycle.cycle_type in {"transfer", "progression"},
        )

    @staticmethod
    def _client_fee_facts_for_visa(cycle, case, visa) -> ClientFeeRuleFacts:
        return visa_fee_facts(
            visa, education_stream=cycle.education_stream, cycle_type=cycle.cycle_type,
            existing_aaie=bool(case["existing_aaie_k12"]),
        )

    def offer_received(self, offer_event_id: int):
        self._require_admin()
        fact = self.facts.offer(offer_event_id)
        event = self._record("offer", fact.id, fact, fact.application_cycle_id)
        return {**event, "projection_status": "projection_only"}

    def final_acceptance_selected(self, acceptance_id: int):
        self._require_admin()
        with self.repository.fee_write_transaction():
            return self._final_acceptance_selected(acceptance_id)

    def _final_acceptance_selected(self, acceptance_id: int):
        fact = self.facts.final_acceptance(acceptance_id)
        if fact.acceptance_status != "active":
            raise ValueError("final acceptance is not active")
        event = self._record("acceptance", fact.id, fact, fact.application_cycle_id)
        case = self.repository.require_by_uid(
            "revenue_commercial_cases", event["commercial_case_uid"]
        )
        component_row = self.connection.execute(
            "SELECT * FROM revenue_enrolment_components WHERE final_acceptance_id=?",
            (fact.id,),
        ).fetchone()
        if component_row:
            component = dict(component_row)
        else:
            component = self.service.link_enrolment_component(
                case["uid"], "school", "final_acceptance", fact.id,
                self.actor_user_id, f"revenue-component:acceptance:{fact.id}",
                final_acceptance_id=fact.id,
            )
        category_result = self._category_commission_result(fact.student_id, fact.application_cycle_id)
        if category_result:
            return {**event, "component": component, **category_result}
        prior = self._existing_school_projection(component)
        if prior:
            return {**event, "component": component, **prior}

        transfer = self._school_projection_is_transfer(fact.application_cycle_id, fact.student_id, component)
        if transfer is None:
            return {**event, "component": component, "commission_status": "NEEDS_ATTENTION",
                    "reason": REVIEW_REQUIRED}

        from revenue.student_intake_tuition import link_offer_tuition

        link_offer_tuition(self.connection, fact.id, self.actor_user_id)
        entity, rule = self._school_entity_and_rule(fact.school_id)
        if not entity:
            self.open_exception(
                "missing_revenue_entity", "enrolment_component", component["uid"],
                "Final institution has no Revenue entity link.",
            )
            return {
                **event, "component": component,
                "commission_status": "NEEDS_ATTENTION",
                "reason": "missing_revenue_entity",
            }
        if not rule:
            self.open_exception(
                "missing_commission_rule", "enrolment_component", component["uid"],
                "Final institution has no active Admin-approved commission rule.",
            )
            return {
                **event, "component": component,
                "commission_status": "NEEDS_ATTENTION",
                "reason": "missing_commission_rule",
            }
        if transfer:
            line = self.service.calculate_zero_commission(
                case["uid"], component["uid"], entity["uid"], rule["uid"],
                "onshore_transfer", self.actor_user_id, "Admin",
                f"revenue-zero-commission:acceptance:{fact.id}",
            )
        else:
            tuition = self.connection.execute(
                """SELECT 1 FROM revenue_tuition_facts
                    WHERE enrolment_component_id=? AND status='active' LIMIT 1""",
                (component["id"],),
            ).fetchone()
            if not tuition:
                self.open_exception(
                    "missing_structured_tuition", "enrolment_component", component["uid"],
                    "Structured tuition is required before commission calculation.",
                )
                return {
                    **event, "component": component,
                    "commission_status": "NEEDS_ATTENTION",
                    "reason": "missing_structured_tuition",
                }
            line = self.service.calculate_commission(
                case["uid"], component["uid"], entity["uid"], rule["uid"],
                self.actor_user_id, "Admin",
                f"revenue-commission:acceptance:{fact.id}",
            )
        if transfer:
            return {
                **event, "component": component,
                "commission_status": "PROJECTED_ZERO", "reason": "onshore_transfer",
                "commission_line": line,
            }
        return {
            **event, "component": component,
            "commission_status": "PROJECTED", "reason": None,
            "commission_line": line,
        }

    def _category_commission_result(self, student_id, cycle_id):
        category = student_category.category_for_student(self.connection, student_id, cycle_id)
        if category == "review":
            return {"commission_status": "HELD", "reason": student_category.REVIEW_REASON}
        if category == "local":
            return {"commission_status": "PROJECTED_ZERO", "reason": student_category.LOCAL_COMMISSION_REASON}
        return None

    def _school_projection_is_transfer(self, cycle_id, student_id, component):
        kind = school_commission_round(self.connection, cycle_id, student_id)
        if kind is None:
            self.open_exception(REVIEW_REQUIRED, "enrolment_component", component["uid"], REVIEW_MESSAGE)
            return None
        return kind == "transfer"

    def _existing_school_projection(self, component):
        prior = self.connection.execute(
            """SELECT l.*, EXISTS(
                 SELECT 1 FROM revenue_audit_events a
                  WHERE a.aggregate_uid=l.uid AND a.action='zero_commission_calculated'
               ) AS zero_marker
               FROM revenue_commission_lines l WHERE l.enrolment_component_id=?
               ORDER BY l.id LIMIT 1""",
            (component["id"],),
        ).fetchone()
        if not prior:
            return None
        line = dict(prior)
        projected_zero = bool(line.pop("zero_marker"))
        line["instalments"] = [
            dict(row) for row in self.connection.execute(
                """SELECT * FROM revenue_commission_instalments
                    WHERE commission_line_id=? ORDER BY instalment_no""", (line["id"],)
            )
        ]
        if projected_zero:
            line["reason_code"] = "onshore_transfer"
            return {"commission_status": "PROJECTED_ZERO", "reason": "onshore_transfer", "commission_line": line}
        return {"commission_status": "PROJECTED", "reason": None, "commission_line": line}

    def coe_changed(self, coe_id: int):
        self._require_admin()
        fact = self.facts.coe(coe_id)
        event = self._record("coe", fact.id, fact, fact.application_cycle_id)
        if fact.application_cycle_id is None:
            return {**event, "coe_status": "unlinked"}
        case = self.connection.execute(
            "SELECT id FROM revenue_commercial_cases WHERE application_cycle_id=?",
            (fact.application_cycle_id,),
        ).fetchone()
        components = self.connection.execute(
            """SELECT * FROM revenue_enrolment_components
                WHERE commercial_case_id=? AND status='active' ORDER BY id""",
            (case["id"],),
        ).fetchall() if case else []
        from current_coe_evidence import durable_replacements_available
        cycle = self.connection.execute(
            "SELECT cycle_type,education_stream FROM application_cycles WHERE id=?",
            (fact.application_cycle_id,),
        ).fetchone() if durable_replacements_available(self.connection) else None
        kind = self.connection.execute(
            "SELECT document_kind FROM coe_oshc WHERE id=?", (fact.id,),
        ).fetchone() if cycle is not None else None
        if cycle is not None and tuple(cycle) == ("initial", "school_education") and kind[0] in {"COE", "COE_CAAW"}:
            from final_school_coe import current_school_coe_rows

            rows = current_school_coe_rows(self.connection, (fact.application_cycle_id,), include_ended=True)
            first = min(rows, key=lambda row: (row["coe_start_date"], row["coe_id"]), default=None)
            if first is None or first["coe_id"] != fact.id:
                return {**event, "coe_status": "needs_component_selection"}
            components = [component for component in components
                          if component["final_acceptance_id"] == first["acceptance_id"]
                          and component["source_kind"] == "final_acceptance"]
        if fact.language_course_name and fact.main_course_name and case:
            acceptance = self.connection.execute(
                """SELECT * FROM cycle_final_acceptances
                    WHERE application_cycle_id=? AND acceptance_status='active'
                    ORDER BY id DESC LIMIT 1""",
                (fact.application_cycle_id,),
            ).fetchone()
            language = self.connection.execute(
                """SELECT * FROM revenue_enrolment_components
                    WHERE commercial_case_id=? AND source_kind='coe_language' AND source_id=?""",
                (case["id"], fact.id),
            ).fetchone()
            if acceptance and not language:
                case_record = self.connection.execute(
                    "SELECT uid FROM revenue_commercial_cases WHERE id=?", (case["id"],)
                ).fetchone()
                self.service.link_enrolment_component(
                    case_record["uid"], "school", "coe_language", fact.id,
                    self.actor_user_id, f"revenue-component:coe-language:{fact.id}",
                    final_acceptance_id=acceptance["id"], coe_oshc_id=fact.id,
                )
                components = self.connection.execute(
                    """SELECT * FROM revenue_enrolment_components
                        WHERE commercial_case_id=? AND status='active' ORDER BY id""",
                    (case["id"],),
                ).fetchall()
            for component in components:
                if component["coe_oshc_id"] != fact.id:
                    self.connection.execute(
                        "UPDATE revenue_enrolment_components SET coe_oshc_id=? WHERE id=?",
                        (fact.id, component["id"]),
                    )
            return {
                **event, "coe_status": "package_context_linked",
                "components": [dict(row) for row in components],
            }
        if len(components) != 1:
            return {**event, "coe_status": "needs_component_selection"}
        component = components[0]
        key = f"revenue-coe-link:{fact.id}:{component['id']}"
        if cycle is not None and kind is not None and kind[0] in {"COE", "COE_CAAW"}:
            key += f":{fact.version}"

        def operation():
            self.connection.execute(
                "UPDATE revenue_enrolment_components SET coe_oshc_id=? WHERE id=?",
                (fact.id, component["id"]),
            )
            return self.repository.require_by_uid(
                "revenue_enrolment_components", component["uid"]
            )

        linked = self.repository.command(
            idempotency_key=key, command_type="coe_context_linked",
            aggregate_type="enrolment_component",
            payload={"coe_id": fact.id, "component_uid": component["uid"]},
            actor_user_id=self.actor_user_id, operation=operation,
        )
        return {**event, "coe_status": "context_linked", "component": linked}

    def tuition_confirmed(
        self, component_uid: str, academic_period: str, fee_component: str,
        tuition_cents: int, authority_level: str, source_reference: str,
        evidence_document_id: int | None = None,
    ):
        self._require_operator()
        fact = self.service.record_tuition(
            component_uid, academic_period, fee_component, tuition_cents,
            authority_level, self.actor_user_id,
            f"revenue-tuition:{component_uid}:{academic_period}:{fee_component}:{source_reference}",
            evidence_document_id,
        )
        return {"tuition_status": "confirmed", "tuition": fact}

    def actual_commencement_confirmed(
        self, component_uid: str, actual_date: str,
        evidence_document_id: int | None,
    ):
        self._require_operator()
        fact = self.service.confirm_commencement(
            component_uid, actual_date, self.actor_user_id,
            f"revenue-commencement:{component_uid}:{actual_date}",
            evidence_document_id,
        )
        return {"commencement_status": "confirmed", "commencement": fact}

    def project_component_commission(
        self, component_uid: str, school_id: int, authoritative_key: str,
    ):
        self._require_admin()
        with self.repository.fee_write_transaction():
            return self._project_school_component(component_uid, school_id, authoritative_key)

    def _project_school_component(self, component_uid, school_id, authoritative_key):
        component = self.repository.require_by_uid(
            "revenue_enrolment_components", component_uid
        )
        case = self.connection.execute(
            "SELECT * FROM revenue_commercial_cases WHERE id=?",
            (component["commercial_case_id"],),
        ).fetchone()
        category_result = self._category_commission_result(case["student_id"], case["application_cycle_id"])
        if category_result:
            return category_result
        prior = self._existing_school_projection(component)
        if prior:
            return prior
        transfer = self._school_projection_is_transfer(case["application_cycle_id"], case["student_id"], component)
        if transfer is None:
            return {"commission_status": "NEEDS_ATTENTION", "reason": REVIEW_REQUIRED}
        entity, rule = self._school_entity_and_rule(school_id)
        if not entity or not rule:
            return {"commission_status": "NEEDS_ATTENTION", "reason": "missing_commission_rule"}
        if transfer:
            line = self.service.calculate_zero_commission(
                case["uid"], component_uid, entity["uid"], rule["uid"], "onshore_transfer",
                self.actor_user_id, "Admin", f"revenue-zero-component-commission:{authoritative_key}",
            )
            return {"commission_status": "PROJECTED_ZERO", "reason": "onshore_transfer", "commission_line": line}
        tuition = self.connection.execute(
            """SELECT 1 FROM revenue_tuition_facts
                WHERE enrolment_component_id=? AND status='active' LIMIT 1""",
            (component["id"],),
        ).fetchone()
        if not tuition:
            return {"commission_status": "NEEDS_ATTENTION", "reason": "missing_structured_tuition"}
        line = self.service.calculate_commission(
            case["uid"], component_uid, entity["uid"], rule["uid"],
            self.actor_user_id, "Admin", f"revenue-component-commission:{authoritative_key}",
        )
        return {"commission_status": "PROJECTED", "commission_line": line}

    def project_higher_education_commission(
        self, component_uid: str, provider_id: int, authoritative_key: str,
    ):
        self._require_admin()
        component = self.repository.require_by_uid(
            "revenue_enrolment_components", component_uid
        )
        if component["component_kind"] not in {"higher_education", "package_segment"}:
            raise ValueError("higher-education component is required")
        case = self.connection.execute(
            "SELECT * FROM revenue_commercial_cases WHERE id=?",
            (component["commercial_case_id"],),
        ).fetchone()
        category_result = self._category_commission_result(case["student_id"], case["application_cycle_id"])
        if category_result:
            return category_result
        entity, rule = self._higher_education_entity_and_rule(provider_id)
        if not entity or not rule:
            return {"commission_status": "NEEDS_ATTENTION", "reason": "missing_commission_rule"}
        tuition = self.connection.execute(
            """SELECT 1 FROM revenue_tuition_facts
                WHERE enrolment_component_id=? AND status='active' LIMIT 1""",
            (component["id"],),
        ).fetchone()
        if not tuition:
            return {"commission_status": "NEEDS_ATTENTION", "reason": "missing_structured_tuition"}
        prior = self.connection.execute(
            "SELECT * FROM revenue_commission_lines WHERE enrolment_component_id=?",
            (component["id"],),
        ).fetchone()
        line = dict(prior) if prior else self.service.calculate_commission(
            case["uid"], component_uid, entity["uid"], rule["uid"],
            self.actor_user_id, "Admin",
            f"revenue-he-commission:{authoritative_key}",
        )
        return {"commission_status": "PROJECTED", "commission_line": line}

    def higher_education_changed(self, application_id: int):
        self._require_admin()
        fact = self.facts.higher_education_application(application_id)
        event = self._record(
            "higher_education", fact.id, fact, fact.application_cycle_id
        )
        case = self.repository.require_by_uid(
            "revenue_commercial_cases", event["commercial_case_uid"]
        )
        component = self.service.link_enrolment_component(
            case["uid"], "higher_education", "higher_education_application",
            fact.id, self.actor_user_id,
            f"revenue-he-component:{fact.id}",
            higher_education_application_id=fact.id,
        )
        category_result = self._category_commission_result(case["student_id"], fact.application_cycle_id)
        if category_result:
            return {**event, "component": component, **category_result}
        entity, rule = self._higher_education_entity_and_rule(fact.provider_id)
        context = {
            "application_id": fact.id,
            "provider_id": fact.provider_id,
            "course_type": fact.course_type,
            "course_name": fact.course_name,
            "intake": fact.intake,
            "submission_channel": fact.submission_channel,
            "master_agent_id": fact.master_agent_id,
            "status": fact.status,
        }
        if not entity:
            self.open_exception(
                "MISSING_PROVIDER_ENTITY", "commercial_case", case["uid"],
                f"HE provider {fact.provider_id} has no active Revenue entity link.",
            )
            return {
                **event, "component": component,
                "authoritative_context": context,
                "provider_status": "NEEDS_ATTENTION",
                "institution_status": "NEEDS_ATTENTION",
                "reason": "missing_provider_entity",
                "provider_entity": None,
            }
        if not rule:
            self.open_exception(
                "MISSING_COMMISSION_RULE", "commercial_case", case["uid"],
                f"HE provider {fact.provider_id} has no active commission rule.",
            )
            return {
                **event, "component": component,
                "authoritative_context": context,
                "provider_status": "READY",
                "institution_status": "NEEDS_ATTENTION",
                "reason": "missing_commission_rule",
                "provider_entity": entity,
                "commission_rule": None,
            }
        master_agent = None
        if fact.submission_channel == "Master Agent":
            master_agent = self._master_agent_entity(fact.master_agent_id)
            if not master_agent:
                self.open_exception(
                    "MISSING_MASTER_AGENT_ENTITY", "commercial_case", case["uid"],
                    "HE Master Agent submission has no active Revenue master-agent entity.",
                )
                return {
                    **event, "component": component,
                    "authoritative_context": context,
                    "provider_status": "READY",
                    "institution_status": "NEEDS_ATTENTION",
                    "reason": "missing_master_agent_entity",
                    "provider_entity": entity,
                    "commission_rule": rule,
                    "master_agent_entity": None,
                }
        return {
            **event, "component": component,
            "authoritative_context": context,
            "provider_status": "READY", "institution_status": "READY",
            "reason": None, "provider_entity": entity,
            "commission_rule": rule, "master_agent_entity": master_agent,
        }

    def open_exception(
        self, exception_code: str, aggregate_type: str, aggregate_uid: str,
        message: str, severity: str = "blocking",
    ):
        self._require_admin()
        # Finish this write when called on a request-scoped connection, while
        # preserving rollback ownership when a caller already has a transaction.
        with self.repository.transaction():
            prior = self.connection.execute(
                """SELECT * FROM revenue_exceptions
                    WHERE exception_code=? AND aggregate_type=? AND aggregate_uid=?
                      AND status='open'""",
                (exception_code, aggregate_type, aggregate_uid),
            ).fetchone()
            if prior:
                return dict(prior)
            uid = new_uid("exception")
            self.connection.execute(
                """INSERT INTO revenue_exceptions(
                     uid,exception_code,severity,aggregate_type,aggregate_uid,message,status,opened_at
                   ) VALUES(?,?,?,?,?,?,'open',?)""",
                (uid, exception_code, severity, aggregate_type, aggregate_uid,
                 message, self.repository.now()),
            )
            return self.repository.require_by_uid("revenue_exceptions", uid)


    def _school_entity_and_rule(self, school_id):
        if school_id is None:
            return None, None
        entity_row = self.connection.execute(
            """SELECT e.* FROM revenue_entities e
                JOIN revenue_entity_provider_links l ON l.revenue_entity_id=e.id
               WHERE l.school_id=? AND l.effective_to IS NULL AND e.status='active'
               ORDER BY l.effective_from DESC,l.id DESC LIMIT 1""",
            (school_id,),
        ).fetchone()
        if not entity_row:
            return None, None
        rule_row = self.connection.execute(
            """SELECT r.* FROM revenue_commission_rule_versions r
                JOIN revenue_contract_versions v ON v.id=r.contract_version_id
                JOIN revenue_contract_groups g ON g.id=v.contract_group_id
                JOIN revenue_documents d ON d.id=v.document_id
               WHERE g.revenue_entity_id=? AND v.status='active' AND r.status='active'
                 AND d.document_kind NOT IN ('school_commission_contract','school_commission_signed_contract')
               ORDER BY r.priority DESC,r.id DESC LIMIT 1""",
            (entity_row["id"],),
        ).fetchone()
        return dict(entity_row), dict(rule_row) if rule_row else None

    def _higher_education_entity_and_rule(self, provider_id):
        if provider_id is None:
            return None, None
        entity_row = self.connection.execute(
            """SELECT e.* FROM revenue_entities e
                JOIN revenue_entity_provider_links l ON l.revenue_entity_id=e.id
               WHERE l.higher_education_provider_id=? AND l.effective_to IS NULL
                 AND e.entity_type='higher_education_provider' AND e.status='active'
               ORDER BY l.effective_from DESC,l.id DESC LIMIT 1""",
            (provider_id,),
        ).fetchone()
        if not entity_row:
            return None, None
        rule_row = self.connection.execute(
            """SELECT r.* FROM revenue_commission_rule_versions r
                JOIN revenue_contract_versions v ON v.id=r.contract_version_id
                JOIN revenue_contract_groups g ON g.id=v.contract_group_id
               WHERE g.revenue_entity_id=? AND v.status='active' AND r.status='active'
               ORDER BY r.priority DESC,r.id DESC LIMIT 1""",
            (entity_row["id"],),
        ).fetchone()
        return dict(entity_row), dict(rule_row) if rule_row else None

    def _master_agent_entity(self, master_agent_id):
        if master_agent_id is None:
            return None
        row = self.connection.execute(
            """SELECT * FROM revenue_entities
                WHERE id=? AND entity_type='master_agent' AND status='active'""",
            (master_agent_id,),
        ).fetchone()
        return dict(row) if row else None
