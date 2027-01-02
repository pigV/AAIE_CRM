"""Application-layer handlers for Revenue UI mutations.

The class validates HTTP-form-shaped input and delegates every financial effect
to ``RevenueService``.  No fee, GST, commission, share, or ledger calculation
lives here.
"""

from __future__ import annotations

from revenue.access_policy import can_operate_revenue

from datetime import date
import os
from pathlib import Path
import sqlite3

from revenue.ai import (
    ContractSuggestion,
    ManualContractSuggestionProvider,
    UnavailableContractSuggestionProvider,
)
from revenue.client_payments import ClientPaymentService
from revenue.client_refunds import ClientRefundService, EVIDENCE_KIND
from revenue.repository import RevenueRepository
from revenue.operational_orchestrator import RevenueOperationalOrchestrator
from revenue.services import RevenueService
from revenue.school_contracts import SchoolCommissionContracts
from revenue.toorak_forecast import ToorakForecast
from revenue.toorak_claims import EVIDENCE_FIELDS, ToorakClaims
from revenue.toorak_settlement import ToorakSettlement
from revenue.uploads import (
    discard_unregistered_upload,
    parse_statement_csv,
    stage_revenue_upload,
)


class DuplicateClientPaymentEvidence(ValueError):
    pass


class RevenueUIActions:
    MANUAL_CONTRACT_FIELDS = frozenset({
        "commission_rate_basis_points",
        "gst_basis_points",
        "fixed_commission_cents",
        "minimum_commission_cents",
        "maximum_commission_cents",
        "tuition_cents",
    })

    def __init__(
        self,
        connection: sqlite3.Connection,
        document_root: Path,
        actor_user_id: int,
        actor_role: str,
        *,
        actor_has_revenue_access: bool = False,
        legacy_document_root: Path | None = None,
        school_pilot=None,
        school_mail_release=None,
    ):
        if not can_operate_revenue(actor_role, actor_has_revenue_access):
            raise PermissionError("Revenue module access is required")
        self.connection = connection
        self.school_pilot = school_pilot
        self.school_mail_release = school_mail_release
        self._legacy_document_root = legacy_document_root
        self._document_root = Path(document_root) if document_root is not None else None
        self.actor_user_id = int(actor_user_id)
        self.actor_role = actor_role
        self.actor_has_revenue_access = bool(actor_has_revenue_access)
        self.repository = RevenueRepository(connection)
        self.service = RevenueService(self.repository)
        self.client_payments = ClientPaymentService(self.repository)

    @property
    def document_root(self):
        from revenue.secure_storage import configured_root, configured_write_root
        configuration = None if self._document_root is None else {'REVENUE_SECURE_STORAGE_ROOT': str(self._document_root)}
        legacy = getattr(self, '_legacy_document_root', None)
        if legacy is not None:
            return configured_write_root(legacy, configuration)
        return configured_root(configuration)

    def historical_collection(self, operation, form, upload=None):
        from decimal import Decimal, InvalidOperation
        from revenue.historical_receipts import HistoricalReceiptService
        service = HistoricalReceiptService(self.repository, self.actor_user_id, self.actor_role,
            actor_has_revenue_access=self.actor_has_revenue_access)
        key = self._required(form, "idempotency_key")
        if operation == "save":
            values = {k: self._optional(form, k) for k in (
                "student_id", "application_cycle_id", "service_kind", "received_date", "currency_code",
                "method_code", "source_note", "contract_state", "visa_case_id", "expected_revision", "review_uid")}
            if "service_subject" in form:
                values["service_subject"] = self._optional(form, "service_subject")
            values["claimed_received"] = str(form.get("claimed_received")) == "1"
            for name in ("agreed_aud_cents", "actual_cents", "settled_aud_cents"):
                raw = str(form.get(name) or "").strip()
                if not raw:
                    values[name] = None
                    continue
                import re
                if not re.fullmatch(r"[0-9]+(?:\.[0-9]{1,2})?", raw):
                    raise ValueError("金额须为最多两位小数的非负数")
                values[name] = int(Decimal(raw) * 100)
            if upload is None:
                return service.save(values, key)
            service._authorize()
            staged = stage_revenue_upload(self.document_root / "historical", upload,
                {".pdf", ".png", ".jpg", ".jpeg"}, payment_evidence=True)
            try:
                with self.repository.transaction():
                    result = service.save(values, key)
                    document = self.service.register_document("historical_payment_evidence",
                        str(staged.path), staged.sha256, staged.mime_type, staged.size_bytes,
                        "upload", self.actor_user_id, key+":document")
                    service.attach(result["uid"], document["uid"], "payment_evidence", key+":evidence")
                    return result
            except BaseException:
                discard_unregistered_upload(staged)
                raise
        if operation == "confirm":
            return service.confirm(self._required(form,"review_uid"), int(self._required(form,"revision")), key,
                                   acknowledged=str(form.get("acknowledged"))=="1")
        if operation == "cancel":
            return service.cancel(self._required(form,"review_uid"), int(self._required(form,"revision")), key)
        if operation != "evidence" or upload is None:
            raise ValueError("请选择历史凭证")
        service._authorize()
        kind = self._required(form,"evidence_kind")
        if kind not in {"payment_evidence", "external_receipt"}: raise ValueError("凭证类型无效")
        staged = stage_revenue_upload(self.document_root / "historical",upload,{".pdf",".png",".jpg",".jpeg"},payment_evidence=True)
        try:
            with self.repository.transaction():
                document=self.service.register_document("historical_"+kind,str(staged.path),staged.sha256,staged.mime_type,staged.size_bytes,"upload",self.actor_user_id,key+":document")
                return service.attach(self._required(form,"review_uid"),document["uid"],kind,key)
        except BaseException:
            discard_unregistered_upload(staged)
            raise

    def upload_contract(self, form: dict, upload) -> dict:
        key = self._required(form, "idempotency_key")
        staged = stage_revenue_upload(
            self.document_root / "contracts", upload, {".pdf", ".docx"}
        )
        try:
            with self.repository.transaction():
                document = self.service.register_document(
                    "commission_contract", str(staged.path), staged.sha256,
                    staged.mime_type, staged.size_bytes, "upload", self.actor_user_id,
                    f"{key}:document",
                )
                contract = self.service.create_contract_version(
                    self._required(form, "entity_uid"), document["uid"],
                    self._required(form, "contract_kind"),
                    self._required(form, "effective_from"), self.actor_user_id,
                    self.actor_role, f"{key}:contract",
                    reference_code=self._optional(form, "reference_code"),
                    actor_has_revenue_access=self.actor_has_revenue_access,
                )
                parse_run = self.service.create_parse_run(
                    contract["uid"], UnavailableContractSuggestionProvider(),
                    self.actor_user_id, self.actor_role, f"{key}:parse",
                    actor_has_revenue_access=self.actor_has_revenue_access,
                )
        except Exception:
            discard_unregistered_upload(staged)
            raise
        return {"document": document, "contract": contract, "parse_run": parse_run}

    def register_school_for_commission(self, form: dict) -> dict:
        self._require_admin()
        pilot = self.school_pilot
        if not pilot or not (pilot.enabled and (pilot.contract_intake or (pilot.self_service and pilot.simulation))):
            raise ValueError("当前环境未开放学校佣金登记。")
        return self._school_contracts().register_school(self._positive_integer(form, "school_id"))

    def register_provider_for_commission(self, form: dict) -> dict:
        return self._school_contracts().register_provider(
            self._positive_integer(form, "higher_education_provider_id"),
        )

    def upload_institution_renewal(self, target, form, upload):
        predecessor = self._required(form, "renewal_of")
        key = self._required(form, "idempotency_key")
        staged = self._stage_signed_school_contract(upload)
        try:
            return self._school_contracts().upload_intake_renewal(target, staged, key, predecessor)
        except Exception:
            discard_unregistered_upload(staged)
            raise

    def upload_authority_commission_draft(self, form, upload, *, review_required=False):
        state = self._required(form, "education_authority")
        key = self._required(form, "idempotency_key")
        if self._optional(form, "signed_confirmed") != "1":
            raise ValueError("请核对并上传已签署的 PDF 合同。")
        staged = self._stage_signed_school_contract(upload)
        try:
            return self._school_contracts().upload_authority_draft(
                state, staged, key, renewal=form.get("renewal") == "1", review_required=review_required,
            )
        except Exception:
            discard_unregistered_upload(staged)
            raise

    def upload_provider_commission_draft(self, form, upload, *, register=False, review_required=False):
        provider_id = self._positive_integer(form, "higher_education_provider_id")
        key = self._required(form, "idempotency_key")
        contracts = self._school_contracts()
        if register:
            contracts.register_provider(provider_id, allow_existing=True)
        contracts.check_intake_provider(provider_id)
        if self._optional(form, "signed_confirmed") != "1":
            raise ValueError("请核对并上传已签署的 PDF 合同。")
        staged = self._stage_signed_school_contract(upload)
        try:
            return contracts.upload_provider_draft(provider_id, staged, key, signed_confirmed=True, review_required=review_required)
        except Exception:
            discard_unregistered_upload(staged)
            raise

    def bind_school_commission_entity(self, form: dict) -> dict:
        self._require_admin()
        return self._school_contracts().bind(
            self._positive_integer(form, "school_id"), self._required(form, "legal_name"),
            self._required(form, "effective_from"), self._required(form, "idempotency_key"),
        )

    def upload_school_commission_contract(self, form: dict, upload) -> dict:
        self._require_admin()
        school_id = self._positive_integer(form, "school_id")
        start = date.fromisoformat(self._required(form, "effective_from"))
        end = date.fromisoformat(self._required(form, "effective_to"))
        if end < start:
            raise ValueError("到期日不得早于生效日。")
        reference = self._optional(form, "reference_code")
        key = self._required(form, "idempotency_key")
        staged = stage_revenue_upload(self.document_root / "school-contracts", upload, {".pdf"})
        return self._school_contracts().upload(
            school_id, start.isoformat(), end.isoformat(), reference, staged, key,
        )

    def _school_rule_inputs(self, form: dict) -> dict:
        return dict(
            sample_tuition=self._required(form, "sample_tuition"),
            rate_percent=self._required(form, "rate_percent"),
            gst_mode=self._required(form, "gst_mode"),
            commencement_days=self._non_negative_integer(form, "commencement_days"),
            required_coe=self._optional(form, "required_coe") == "1",
            clause_reference=self._required(form, "clause_reference"),
            evidence_text=self._required(form, "evidence_text"),
        )

    def preview_school_commission_rule(self, form: dict) -> dict:
        self._require_admin()
        preview = self._school_contracts().preview(
            self._positive_integer(form, "school_id"), self._required(form, "contract_version_uid"),
            **self._school_rule_inputs(form),
        )
        fields = (
            "school_id", "contract_version_uid", "sample_tuition", "rate_percent", "gst_mode",
            "commencement_days", "required_coe", "clause_reference", "evidence_text",
        )
        return {**preview, "confirmation_fields": {field: self._value(form, field) for field in fields}}

    def activate_school_commission_rule(self, form: dict) -> dict:
        self._require_admin()
        return self._school_contracts().activate(
            self._positive_integer(form, "school_id"), self._required(form, "contract_version_uid"),
            self._school_rule_inputs(form), self._required(form, "preview_digest"),
            self._required(form, "idempotency_key"),
        )

    def _stage_signed_school_contract(self, upload):
        if self.school_pilot and (
            not self.school_pilot.simulation or os.environ.get("AAIE_SCHOOL_CONTRACT_PDF_ROOT")
        ):
            from revenue.school_contract_storage import configured_contract_store
            return stage_revenue_upload(None, upload, {".pdf"},
                                        encrypted_store=configured_contract_store())
        return stage_revenue_upload(self.document_root / "school-contracts", upload, {".pdf"})

    def upload_toorak_draft(self, form: dict, upload, *, analysis_required=False) -> dict:
        self._require_admin()
        school_id = self._positive_integer(form, "school_id")
        key = self._required(form, "idempotency_key")
        staged = self._stage_signed_school_contract(upload)
        return self._school_contracts().upload_toorak_draft(
            school_id,staged,key,signed_confirmed=self._optional(form,"signed_confirmed")=="1",
            analysis_required=analysis_required,
        )

    def upload_configurable_school_draft(self, form, upload, *, analyze_pdf=False, register=False, review_required=False):
        school_id = self._positive_integer(form,"school_id")
        key = self._required(form,"idempotency_key")
        contracts = self._school_contracts()
        if contracts.contract_intake and contracts.entity_id == 0:
            if register:
                contracts.register_school(school_id, allow_existing=True)
            contracts.check_intake_school(school_id)
        staged = self._stage_signed_school_contract(upload)
        try:
            return contracts.upload_configurable_draft(
                school_id,staged,key,signed_confirmed=self._optional(form,"signed_confirmed")=="1",
                analyze_pdf=analyze_pdf, review_required=review_required,
            )
        except Exception:
            discard_unregistered_upload(staged)
            raise

    def _configurable_school_inputs(self, form):
        names = ("school_id","draft_uid","effective_from","effective_to","sample_tuition","gst_mode",
                 "commencement_days","payment_days","registration_required","clause_reference",
                 "rate_percent","tuition_kind","visa_subclasses","rate_percent_2","tuition_kind_2","visa_subclasses_2")
        fields = {name:self._optional(form,name) or "" for name in names}
        fields["registration_required"] = fields["registration_required"] or "0"
        tiers = []
        for suffix in ("","_2"):
            if suffix and not fields["rate_percent"+suffix]:
                continue
            tiers.append({
                "rate_percent":fields["rate_percent"+suffix],
                "tuition_kind":fields["tuition_kind"+suffix] or "any",
                "visa_subclasses":[part.strip() for part in fields["visa_subclasses"+suffix].split(",") if part.strip()],
            })
        inputs = {key:fields[key] for key in (
            "effective_from","effective_to","sample_tuition","gst_mode","commencement_days",
            "payment_days","registration_required","clause_reference",
        )}
        if self.school_pilot and self.school_pilot.entity_id == 0:
            fields["onboarding"] = "1"
            payer = self._optional(form, "payer_name")
            if payer:
                fields["payer_name"] = payer
                inputs["payer_name"] = payer
        return fields,{**inputs,"tiers":tiers}

    def preview_configurable_school_rule(self, form):
        fields,inputs = self._configurable_school_inputs(form)
        preview = self._school_contracts().preview_configurable(fields["draft_uid"],inputs)
        return {**preview,"confirmation_fields":fields}

    def activate_configurable_school_rule(self, form):
        fields,inputs = self._configurable_school_inputs(form)
        return self._school_contracts().activate_configurable(
            fields["draft_uid"],inputs,self._required(form,"preview_digest"),self._required(form,"idempotency_key"),
        )

    def _toorak_inputs(self, form: dict) -> dict:
        required = ("local_tuition", "international_tuition", "local_visa", "international_visa")
        optional = ("gst_mode", "effective_from", "effective_to")
        return {**{key: self._required(form, key) for key in required},
                **{key: self._optional(form, key) or "" for key in optional}}

    def preview_toorak_rule(self, form: dict) -> dict:
        draft_uid = self._required(form, "draft_uid")
        inputs = self._toorak_inputs(form)
        preview = self._school_contracts().preview_toorak(draft_uid, inputs)
        return {**preview, "confirmation_fields": {**inputs, "draft_uid": draft_uid}}

    def activate_toorak_rule(self, form: dict) -> dict:
        return self._school_contracts().activate_toorak(
            self._required(form, "draft_uid"), self._toorak_inputs(form),
            self._required(form, "preview_digest"), self._required(form, "idempotency_key"),
        )

    def preview_toorak_forecast(self, case_uid, form):
        return ToorakForecast(self.service,self.actor_user_id,self.actor_role,**self._school_scope()).preview(
            case_uid, self._required(form, "component_uid"), self._optional(form, "confirm_other") == "1",
        )

    def save_toorak_forecast(self, case_uid, form):
        return ToorakForecast(self.service,self.actor_user_id,self.actor_role,**self._school_scope()).save(
            case_uid, self._required(form, "component_uid"), self._optional(form, "confirm_other") == "1",
            self._required(form, "preview_digest"),
        )

    def _toorak_claim_inputs(self, form):
        if self.school_pilot:
            evidence = {key:value for key,_,_ in EVIDENCE_FIELDS if (value := self._optional(form,key))}
        else:
            evidence = {key:self._positive_integer(form,key) for key,_,_ in EVIDENCE_FIELDS}
        return (
            self._required(form,"line_uid"),
            evidence,
            self._required(form,"recruited"), self._optional(form,"reviewed") == "1",
        )

    def _toorak_claims(self):
        self._require_admin()
        library = (getattr(self.school_pilot, "template_library_entity_id", None)
                   or getattr(self.school_pilot, "entity_id", None))
        return ToorakClaims(self.service,self.actor_user_id,self.actor_role,lambda: self.document_root,
                            mail_release=self.school_mail_release,library_entity_id=library,
                            issuer_profile_entity_id=getattr(self.school_pilot, "issuer_profile_entity_id", None),
                            **self._school_scope())

    def upload_toorak_claim_evidence(self, case_uid, form, upload):
        if not self.school_pilot:
            raise ValueError("仅正式试点支持上传申领凭证。")
        category = self._required(form,"evidence_kind")
        field = next((key for key,kind,_ in EVIDENCE_FIELDS if kind==category),None)
        if field is None:
            raise ValueError("请选择支持的申领凭证类型。")
        key = self._required(form,"idempotency_key")
        staged = stage_revenue_upload(self.document_root/"school-commission-claim-intake",upload,{".pdf"})
        try:
            return self._toorak_claims().register_evidence(case_uid,field,staged,key)
        except Exception:
            discard_unregistered_upload(staged)
            raise

    def preview_toorak_claim(self, case_uid, form):
        return self._toorak_claims().preview(case_uid,*self._toorak_claim_inputs(form))

    def issue_toorak_claim(self, case_uid, form):
        return self._toorak_claims().issue_claim(
            case_uid,*self._toorak_claim_inputs(form),self._required(form,"preview_digest"),
        )

    def issue_toorak_invoice(self, case_uid, form):
        revisions = None
        if {"template_revision","finance_revision"}.issubset(form):
            revisions = tuple(self._optional(form,key) or "" for key in ("template_revision","finance_revision"))
        return self._toorak_claims().issue_invoice(
            case_uid,self._required(form,"claim_uid"),self._optional(form,"template_confirmed") == "1",revisions,
        )

    def _toorak_settlement(self):
        pilot = self.school_pilot
        kwargs = {"formal":True,"entity_id":pilot.entity_id,"simulation":pilot.simulation} if pilot else {}
        return ToorakSettlement(self.service,self.actor_user_id,self.actor_role,**kwargs)

    def confirm_toorak_delivery(self, case_uid, form, upload):
        self._require_admin()
        invoice_uid = self._required(form,"invoice_uid")
        received_on = self._required(form,"received_on")
        term_days = self._optional(form,"term_days") or "30"
        if term_days not in {"0","7","15","30"}:
            raise ValueError("请选择立即到期、7 天、15 天或 30 天。")
        staged = stage_revenue_upload(self.document_root/"toorak-delivery-evidence",upload,{".pdf"})
        return self._toorak_settlement().delivery(case_uid,invoice_uid,received_on,staged,int(term_days))

    def record_toorak_payment(self, case_uid, form, upload):
        self._require_admin()
        invoice_uid = self._required(form,"invoice_uid")
        received_on = self._required(form,"received_on")
        reference = self._required(form,"bank_reference")
        amount = SchoolCommissionContracts._hundredths(self._required(form,"amount_aud"))
        allocations = {}
        for key in form:
            if key.startswith("allocation_"):
                value = self._optional(form,key)
                if value is not None:
                    cents = SchoolCommissionContracts._hundredths(value)
                    if cents:
                        allocations[key.removeprefix("allocation_")] = cents
        staged = stage_revenue_upload(self.document_root/"toorak-remittance-evidence",upload,{".pdf"})
        return self._toorak_settlement().payment(
            case_uid,invoice_uid,amount,received_on,reference,staged,allocations or None,
        )

    def confirm_toorak_reconciliation(self, case_uid, form):
        return self._toorak_settlement().reconcile(
            case_uid,self._required(form,"invoice_uid"),self._optional(form,"reviewed")=="1",
        )

    def _school_scope(self):
        pilot = self.school_pilot
        return {"formal":True,"school_id":pilot.school_id,"entity_id":pilot.entity_id,
                "simulation":pilot.simulation} if pilot else {}

    def _school_contracts(self):
        return SchoolCommissionContracts(
            self.service, self.actor_user_id, self.actor_role,
            toorak_draft_release=bool(self.school_pilot and self.school_pilot.toorak_draft_release),
            contract_intake=bool(self.school_pilot and self.school_pilot.contract_intake),
            education_authorities=getattr(self.school_pilot, "education_authorities", ()),
            **self._school_scope(),
        )

    def import_master_agent_statement(self, form: dict, upload) -> dict:
        key = self._required(form, "idempotency_key")
        master_uid = self._optional(form, "master_agent_entity_uid")
        provider_uid = self._optional(form, "provider_entity_uid")
        if not master_uid or not provider_uid:
            master_uid, provider_uid = self._pair(form, "entity_pair")
        items = parse_statement_csv(upload.data)
        staged = stage_revenue_upload(
            self.document_root / "statements", upload, {".csv"}, max_bytes=10 * 1024 * 1024
        )
        try:
            with self.repository.transaction():
                document = self.service.register_document(
                    "master_agent_statement", str(staged.path), staged.sha256,
                    staged.mime_type, staged.size_bytes, "imported", self.actor_user_id,
                    f"{key}:document",
                )
                statement = self.service.import_statement(
                    master_uid, provider_uid, document["uid"],
                    self._required(form, "statement_reference"), items,
                    self.actor_user_id, self.actor_role, f"{key}:statement",
                    period_start=self._optional(form, "period_start"),
                    period_end=self._optional(form, "period_end"),
                    actor_has_revenue_access=self.actor_has_revenue_access,
                )
        except Exception:
            discard_unregistered_upload(staged)
            raise
        return {"document": document, "statement": statement}

    def add_manual_contract_extraction(self, form: dict) -> dict:
        contract_uid = self._required(form, "contract_version_uid")
        self._reject_school_managed_contract(contract_uid)
        field_name = self._required(form, "field_name")
        if field_name not in self.MANUAL_CONTRACT_FIELDS:
            raise ValueError("不支持此合同字段。")
        value = self._required(form, "suggested_value")
        if not value.isdigit():
            raise ValueError("合同金额或比例必须使用非负整数。")
        provider = ManualContractSuggestionProvider([
            ContractSuggestion(
                field_name=field_name,
                suggested_value=value,
                page_number=None,
                clause_reference=self._optional(form, "clause_reference"),
                evidence_text=self._required(form, "evidence_text"),
                confidence_basis_points=10000,
            )
        ])
        return self.service.create_parse_run(
            contract_uid, provider,
            self.actor_user_id, self.actor_role,
            self._required(form, "idempotency_key"),
            actor_has_revenue_access=self.actor_has_revenue_access,
        )

    def review_contract_extraction(self, form: dict) -> dict:
        self._require_admin()
        decision = self._required(form, "decision")
        if decision not in {"accept", "reject"}:
            raise ValueError("审核决定无效。")
        confirmed = self._optional(form, "confirmed_value")
        extraction_uid = self._required(form,"extraction_uid")
        contract = self.connection.execute(
            """SELECT v.uid FROM revenue_contract_extractions e
               JOIN revenue_contract_parse_runs r ON r.id=e.parse_run_id
               JOIN revenue_contract_versions v ON v.id=r.contract_version_id WHERE e.uid=?""",
            (extraction_uid,),
        ).fetchone()
        if contract:
            self._reject_school_managed_contract(contract["uid"])
        return self.service.review_extraction(
            extraction_uid,
            confirmed if decision == "accept" else None,
            decision == "accept", self.actor_user_id, self.actor_role,
            self._required(form, "idempotency_key"),
        )

    def activate_contract(self, form: dict) -> dict:
        self._require_admin()
        contract_uid = self._required(form, "contract_version_uid")
        self._reject_school_managed_contract(contract_uid)
        return self.service.activate_contract_version(
            contract_uid,
            self.actor_user_id, self.actor_role,
            self._required(form, "idempotency_key"),
        )

    def _reject_school_managed_contract(self, contract_uid):
        if self.connection.execute(
            """SELECT 1 FROM revenue_contract_versions v
                 JOIN revenue_documents d ON d.id=v.document_id
                WHERE v.uid=? AND d.document_kind IN ('school_commission_contract','school_commission_signed_contract')""",
            (contract_uid,),
        ).fetchone():
            raise ValueError("请使用学校佣金合同 V1 的审核及激活流程。")

    def issue_direct_claim(self, form: dict) -> dict:
        line_uid = self._optional(form, "commission_line_uid")
        instalment_no = self._optional(form, "instalment_no")
        if not line_uid or not instalment_no:
            line_uid, instalment_no = self._pair(form, "claim_target")
        return self.service.issue_claim(
            line_uid,
            [{
                "instalment_no": self._positive_integer_value(instalment_no, "instalment_no"),
                "claimed_cents": self._positive_integer(form, "claimed_cents"),
            }],
            self._required(form, "claim_date"), self.actor_user_id,
            self.actor_role, self._required(form, "idempotency_key"),
            claim_kind="direct",
            actor_has_revenue_access=self.actor_has_revenue_access,
        )

    def record_client_payment(self, form: dict, upload=None, *, independent_visa=False) -> dict:
        payment_service = self.client_payments
        if independent_visa:
            from revenue.independent_visa_fees import IndependentVisaPayments
            payment_service = IndependentVisaPayments(self.repository)
        key = self._required(form, "idempotency_key")
        staged = None
        document = None
        if upload is not None:
            staged = stage_revenue_upload(
                self.document_root / "client-payments",
                upload,
                {".png", ".jpg", ".jpeg", ".pdf"},
                payment_evidence=True,
            )
        try:
            if staged:
                with self.repository.transaction():
                    try:
                        document = self.service.register_document(
                            "client_payment_evidence", str(staged.path), staged.sha256,
                            staged.mime_type, staged.size_bytes, "upload",
                            self.actor_user_id, f"{key}:evidence",
                        )
                    except sqlite3.IntegrityError as error:
                        if getattr(error, "sqlite_errorcode", None) != sqlite3.SQLITE_CONSTRAINT_UNIQUE:
                            raise
                        used = self.connection.execute(
                            """SELECT 1 FROM revenue_documents d
                                 JOIN revenue_payments p ON p.evidence_document_id=d.id
                                WHERE d.document_kind='client_payment_evidence'
                                  AND d.storage_path=? AND d.sha256=? AND d.version_no=1
                                LIMIT 1""",
                            (str(staged.path), staged.sha256),
                        ).fetchone()
                        if not used:
                            raise
                        raise DuplicateClientPaymentEvidence(
                            "此凭证已用于一笔收款，请先核对已有记录。"
                        ) from error
                    result = payment_service.record_client_payment(
                        fee_item_uid=self._required(form, "fee_item_uid"),
                        payment_method_code=self._required(form, "payment_method_code"),
                        actual_currency_code=self._required(form, "actual_currency_code"),
                        actual_amount_cents=self._positive_integer(form, "actual_amount_cents"),
                        allocated_base_cents=self._positive_integer(form, "allocated_base_cents"),
                        received_date=self._required(form, "received_date"),
                        external_reference=self._optional(form, "external_reference"),
                        evidence_document_uid=document["uid"],
                        actor_user_id=self.actor_user_id,
                        actor_role=self.actor_role,
                        actor_has_revenue_access=self.actor_has_revenue_access,
                        idempotency_key=key,
                    )
            else:
                result = payment_service.record_client_payment(
                    fee_item_uid=self._required(form, "fee_item_uid"),
                    payment_method_code=self._required(form, "payment_method_code"),
                    actual_currency_code=self._required(form, "actual_currency_code"),
                    actual_amount_cents=self._positive_integer(form, "actual_amount_cents"),
                    allocated_base_cents=self._positive_integer(form, "allocated_base_cents"),
                    received_date=self._required(form, "received_date"),
                    external_reference=self._optional(form, "external_reference"),
                    evidence_document_uid=None,
                    actor_user_id=self.actor_user_id,
                    actor_role=self.actor_role,
                    actor_has_revenue_access=self.actor_has_revenue_access,
                    idempotency_key=key,
                )
        except Exception:
            if staged:
                discard_unregistered_upload(staged)
            raise
        return {**result, "evidence_document": document}

    def record_combined_client_payment(self, form: dict, *, scoped_case_uid: str) -> dict:
        from revenue.combined_collections import record_combined_collection
        from revenue.money import aud_cents

        if form.get("combined_confirmed") != "1":
            raise ValueError("请明确确认两项收费属于同一笔到账。")
        try:
            total = aud_cents(self._required(form, "combined_original_total"))
            allocated = aud_cents(self._required(form, "combined_allocated_aud"))
        except ValueError as exc:
            raise ValueError("请填写有效的原币到账总额和澳元分配金额，最多两位小数。") from exc
        return record_combined_collection(
            self.client_payments,
            source_payment_uid=self._required(form, "source_payment_uid"),
            fee_item_uid=self._required(form, "fee_item_uid"),
            total_cents=total,
            allocated_base_cents=allocated,
            transaction_reference=self._optional(form, "combined_reference"),
            actor_user_id=self.actor_user_id,
            actor_role=self.actor_role,
            actor_has_revenue_access=self.actor_has_revenue_access,
            idempotency_key=self._required(form, "idempotency_key"),
            scoped_case_uid=scoped_case_uid,
        )

    def record_client_refund(self, form: dict, upload, *, historical_case_uid=None) -> dict:
        from revenue.money import aud_cents

        if not can_operate_revenue(self.actor_role, self.actor_has_revenue_access):
            raise PermissionError("Revenue module access is required")
        key = self._required(form, "idempotency_key")
        try:
            amount = aud_cents(self._required(form, "amount"))
        except ValueError as exc:
            raise ValueError("退款金额须大于零，最多两位小数。") from exc
        if upload is None:
            raise ValueError("请上传退款凭证。")
        staged = stage_revenue_upload(
            self.document_root / "client-refunds", upload, {".png", ".jpg", ".jpeg", ".pdf"},
            payment_evidence=True,
        )
        try:
            with self.repository.fee_write_transaction():
                document = self.service.register_document(
                    EVIDENCE_KIND, str(staged.path), staged.sha256, staged.mime_type,
                    staged.size_bytes, "upload", self.actor_user_id, f"{key}:evidence",
                )
                refunds = ClientRefundService(self.repository)
                facts = dict(payment_uid=self._required(form, "payment_uid"), actual_amount_cents=amount,
                    refunded_at=self._required(form, "refunded_at"), reason=self._required(form, "reason"),
                    evidence_document_uid=document["uid"], actor_user_id=self.actor_user_id,
                    actor_role=self.actor_role, actor_has_revenue_access=self.actor_has_revenue_access,
                    idempotency_key=key)
                if historical_case_uid:
                    return refunds.record_historical(case_uid=historical_case_uid, **facts)
                return refunds.record(melbourne_offset=self._optional(form, "melbourne_offset") or "", **facts)
        except Exception:
            discard_unregistered_upload(staged)
            raise

    def issue_client_receipt(
        self, form: dict, *, issuer_name: str, issuer_abn: str
    ) -> dict:
        return self.client_payments.issue_client_receipt(
            payment_uid=self._required(form, "payment_uid"),
            document_root=self.document_root / "receipts",
            actor_user_id=self.actor_user_id,
            actor_role=self.actor_role,
            actor_has_revenue_access=self.actor_has_revenue_access,
            idempotency_key=self._required(form, "idempotency_key"),
            issuer_name=issuer_name,
            issuer_abn=issuer_abn,
        )

    def issue_client_invoice(self, form: dict) -> dict:
        fee_item_uids = [
            value.strip()
            for value in self._required(form, "fee_item_uids").split(",")
            if value.strip()
        ]
        if not fee_item_uids or len(fee_item_uids) != len(set(fee_item_uids)):
            raise ValueError("fee_item_uids must contain unique fee items")
        payment_method_code = self._optional(form, "payment_method_code")
        planned = (
            [{"method_code": payment_method_code}]
            if payment_method_code else None
        )
        return self.service.issue_invoice(
            fee_item_uids, self.actor_user_id,
            self._required(form, "idempotency_key"),
            self._required(form, "issue_date"),
            self._optional(form, "due_date"),
            planned_payment_allocations=planned,
        )

    def record_first_year_tuition(self, form: dict, *, upload=None, read_offer=None) -> dict:
        from revenue.first_year_tuition import (
            OFFER_EXTENSIONS, OFFER_KIND, SCHEDULE_KIND, component_offers,
            first_year_records, school_components,
        )
        from revenue.money import aud_cents
        from revenue.tuition_storage import TuitionEvidenceStorage

        case_uid = self._required(form, "case_uid")
        component_uid = self._required(form, "component_uid")
        key = "first-year-tuition:" + self._required(form, "idempotency_key")
        cents = aud_cents(self._required(form, "tuition_aud"))
        if cents <= 0:
            raise ValueError("首年学费须大于 AUD 0。")
        offer_id = self._optional(form, "offer_id")
        if offer_id and upload is not None:
            raise ValueError("请选择一份已有 Offer 或上传一份 Fee Schedule PDF。")

        with self.repository.transaction():
            component = next((row for row in school_components(self.connection, case_uid)
                              if row["uid"] == component_uid), None)
            if component is None:
                raise ValueError("该入学组成不属于当前档案，或录取已失效。")
            prior_rows = first_year_records(self.connection, component["id"])
            if len(prior_rows) > 1 or (prior_rows and prior_rows[0]["currency_code"] != "AUD"):
                raise ValueError("请先核对该入学组成已有的首年学费记录和币种。")
            prior = prior_rows[0] if prior_rows else None
            kind = SCHEDULE_KIND
            if offer_id:
                offer = next((row for row in component_offers(self.connection, component)
                              if str(row["id"]) == offer_id), None)
                if offer is None or read_offer is None:
                    raise ValueError("请选择该学生、该申请周期及该学校下有效的 Offer。")
                upload = read_offer(offer)
                kind = OFFER_KIND
            if upload is None and (prior is None or prior["evidence_document_id"] is None):
                raise ValueError("请选择已有 Offer 或上传 Fee Schedule PDF 作为学费凭证。")
            staged = (
                TuitionEvidenceStorage(self._legacy_document_root, self._document_root).stage(
                    upload, OFFER_EXTENSIONS if offer_id else {".pdf"},
                ) if upload is not None else None
            )
            source_label = (f"Offer #{offer_id} · {staged.original_filename}" if offer_id
                            else f"Fee Schedule · {staged.original_filename}" if staged
                            else prior["source_label"] or "已关联的学费凭证")

            def save():
                if staged is not None:
                    existing = self.connection.execute(
                        """SELECT id FROM revenue_documents
                            WHERE document_kind=? AND storage_path=? AND sha256=? AND size_bytes=?""",
                        (kind, str(staged.path), staged.sha256, staged.size_bytes),
                    ).fetchone()
                    if existing:
                        evidence_id = existing["id"]
                    else:
                        evidence_id = self.service.register_document(
                            kind, str(staged.path), staged.sha256, staged.mime_type, staged.size_bytes,
                            "imported" if offer_id else "upload", self.actor_user_id, key + ":document",
                        )["id"]
                else:
                    evidence_id = prior["evidence_document_id"]
                authority = (prior["authority_level"] if prior and prior["authority_level"] != "estimated"
                             else "official")
                if prior and prior["tuition_cents"] == cents:
                    self.connection.execute(
                        """UPDATE revenue_tuition_facts
                              SET evidence_document_id=?, authority_level=?, confirmed_by=?
                            WHERE id=?""", (evidence_id, authority, self.actor_user_id, prior["id"]),
                    )
                    fact = self.repository.require_by_uid("revenue_tuition_facts", prior["uid"])
                else:
                    if prior and self.connection.execute(
                        "SELECT 1 FROM revenue_tuition_adjustments WHERE tuition_fact_id=?", (prior["id"],),
                    ).fetchone():
                        raise ValueError("该学费已有减免或调整，请先核对调整后再更改学费金额。")
                    fact = self.service.record_tuition(
                        component_uid, prior["academic_period"] if prior else "year_1",
                        prior["fee_component"] if prior else "tuition", cents, authority,
                        self.actor_user_id, key + ":tuition", evidence_id,
                    )
                return {**fact, "source_label": source_label, "commercial_case_uid": case_uid}

            return self.repository.command(
                idempotency_key=key, command_type="first_year_tuition_saved", aggregate_type="tuition_fact",
                payload={"case_uid":case_uid,"component_uid":component_uid,"tuition_cents":cents,
                         "offer_id":offer_id,"file_hash":staged.sha256 if staged else None,
                         "source_label":source_label},
                actor_user_id=self.actor_user_id, operation=save,
            )

    def record_structured_tuition(self, form: dict) -> dict:
        component_uid = self._required(form, "component_uid")
        authority_level = self._required(form, "authority_level")
        if authority_level not in {"official", "manual", "estimated"}:
            raise ValueError("invalid tuition authority")
        orchestrator = RevenueOperationalOrchestrator(
            self.connection, self.actor_user_id, self.actor_role,
            actor_has_revenue_access=self.actor_has_revenue_access,
        )
        result = orchestrator.tuition_confirmed(
            component_uid,
            self._required(form, "academic_period"),
            self._required(form, "fee_component"),
            self._non_negative_integer(form, "tuition_cents"),
            authority_level,
            self._required(form, "source_reference"),
            self._optional_integer(form, "evidence_document_id"),
        )
        return {**result, "commercial_case_uid": self._case_uid(component_uid)}

    def confirm_actual_commencement(self, form: dict) -> dict:
        case_uid = self._optional(form, "school_case_uid")
        if case_uid:
            from revenue.school_commencement import confirm_school_commencement

            result = confirm_school_commencement(self, None, form, case_uid=case_uid)
            return {**result, "commercial_case_uid": case_uid}
        component_uid = self._required(form, "component_uid")
        component = self.repository.require_by_uid("revenue_enrolment_components", component_uid)
        if component["component_kind"] == "school":
            from revenue.school_commencement import confirm_school_commencement

            result = confirm_school_commencement(self, component, form)
            return {**result, "commercial_case_uid": self._case_uid(component_uid)}
        orchestrator = RevenueOperationalOrchestrator(
            self.connection, self.actor_user_id, self.actor_role,
            actor_has_revenue_access=self.actor_has_revenue_access,
        )
        result = orchestrator.actual_commencement_confirmed(
            component_uid,
            self._required(form, "actual_commencement_date"),
            self._optional_integer(form, "evidence_document_id"),
        )
        return {**result, "commercial_case_uid": self._case_uid(component_uid)}

    def _case_uid(self, component_uid: str) -> str:
        row = self.connection.execute(
            """SELECT c.uid FROM revenue_enrolment_components e
                 JOIN revenue_commercial_cases c ON c.id=e.commercial_case_id
                WHERE e.uid=?""",
            (component_uid,),
        ).fetchone()
        if not row:
            raise LookupError("Revenue Commercial Case not found")
        return str(row[0])

    def issue_direct_commission_invoice(self, form: dict) -> dict:
        return self.service.issue_direct_commission_invoice(
            self._required(form, "claim_uid"), self.actor_user_id, self.actor_role,
            self._required(form, "idempotency_key"),
            self._required(form, "issue_date"),
            self._optional(form, "due_date"),
            actor_has_revenue_access=self.actor_has_revenue_access,
        )

    def record_direct_commission_payment(self, form: dict) -> dict:
        line_uid, entity_uid = self._pair(form, "payment_target")
        return self.service.reconcile_direct_commission_payment(
            line_uid, self._positive_integer(form, "amount_cents"), entity_uid,
            self._required(form, "received_date"), self.actor_user_id,
            self.actor_role, self._required(form, "idempotency_key"),
            actor_has_revenue_access=self.actor_has_revenue_access,
        )

    def confirm_master_agent_match(self, form: dict) -> dict:
        return self.service.confirm_statement_match(
            self._required(form, "suggestion_uid"), self.actor_user_id,
            self.actor_role, self._required(form, "idempotency_key"),
            actor_has_revenue_access=self.actor_has_revenue_access,
        )

    def issue_master_agent_invoice(self, form: dict) -> dict:
        return self.service.issue_master_agent_invoice(
            self._required(form, "statement_item_uid"), self.actor_user_id,
            self.actor_role, self._required(form, "idempotency_key"),
            self._required(form, "issue_date"), self._optional(form, "due_date"),
            actor_has_revenue_access=self.actor_has_revenue_access,
        )

    def record_master_agent_payment(self, form: dict) -> dict:
        item_uid, master_uid = self._pair(form, "payment_target")
        return self.service.reconcile_statement_payment(
            item_uid, self._positive_integer(form, "amount_cents"), master_uid,
            self._required(form, "received_date"), self.actor_user_id,
            self.actor_role, self._required(form, "idempotency_key"),
            actor_has_revenue_access=self.actor_has_revenue_access,
        )

    def _require_admin(self):
        if self.actor_role != "Admin":
            raise PermissionError("exact Admin role is required")

    @staticmethod
    def _value(form: dict, key: str):
        value = form.get(key, "")
        if isinstance(value, (list, tuple)):
            value = value[-1] if value else ""
        return value

    @classmethod
    def _required(cls, form: dict, key: str) -> str:
        value = str(cls._value(form, key) or "").strip()
        if not value:
            raise ValueError(f"{key} is required")
        return value

    @classmethod
    def _optional(cls, form: dict, key: str) -> str | None:
        value = str(cls._value(form, key) or "").strip()
        return value or None

    @classmethod
    def _positive_integer(cls, form: dict, key: str) -> int:
        raw = cls._required(form, key)
        return cls._positive_integer_value(raw, key)

    @classmethod
    def _non_negative_integer(cls, form: dict, key: str) -> int:
        raw = cls._required(form, key)
        if not raw.isdigit():
            raise ValueError(f"{key} must be non-negative integer cents")
        return int(raw)

    @classmethod
    def _optional_integer(cls, form: dict, key: str) -> int | None:
        raw = cls._optional(form, key)
        if raw is None:
            return None
        if not raw.isdigit() or int(raw) <= 0:
            raise ValueError(f"{key} must be a positive integer")
        return int(raw)

    @staticmethod
    def _positive_integer_value(raw: str, key: str) -> int:
        if not raw.isdigit() or int(raw) <= 0:
            raise ValueError(f"{key} must be positive integer cents")
        return int(raw)

    @classmethod
    def _pair(cls, form: dict, key: str) -> tuple[str, str]:
        value = cls._required(form, key)
        first, separator, second = value.partition("|")
        if not separator or not first.strip() or not second.strip():
            raise ValueError(f"{key} is invalid")
        return first.strip(), second.strip()
