"""Lifecycle and approval records for a school commission invoice draft."""

import json

from revenue.act_invoice import TARGET, stage_for
from revenue.repository import new_uid
from revenue.school_commencement import can_confirm_coe

WITHDRAWN = "institution_commission_invoice_draft_withdrawn"
REVIEWED = "institution_commission_invoice_draft_reviewed"


def _event(db, action, draft):
    row = db.execute(
        """SELECT after_json FROM revenue_audit_events
            WHERE action=? AND aggregate_uid=?
              AND json_extract(after_json,'$.contract_uid')=?
              AND json_extract(after_json,'$.simulation')=? ORDER BY id DESC LIMIT 1""",
        (action, draft["uid"], draft["contract_draft_uid"], int(draft["simulation"])),
    ).fetchone()
    return json.loads(row[0]) if row else None


def withdrawal(db, draft):
    return _event(db, WITHDRAWN, draft)


def _identity(draft):
    return {"uid": draft["uid"], "contract_uid": draft["contract_draft_uid"],
            "simulation": draft["simulation"]}


def withdraw(workflow, draft_uid, reason, key):
    if not can_confirm_coe(workflow.db, workflow.actor):
        raise PermissionError("仅指定佣金核对账号可以撤回发票草稿。")
    reason = str(reason or "").strip()
    if not reason or len(reason) > 600:
        raise ValueError("请填写草稿撤回原因（最多 600 字）。")
    with workflow.repo.fee_write_transaction():
        draft = workflow.invoice(draft_uid)
        if not draft:
            raise LookupError(draft_uid)
        identity = _identity(draft)
        def operation():
            if workflow.invoice_issued(draft_uid) or (
                workflow.target == TARGET and stage_for(workflow.db, draft)["initial"]
            ):
                raise ValueError("已签发或已归档初始发票的草稿须人工核对差额。")
            if withdrawal(workflow.db, draft):
                raise ValueError("该草稿已撤回。")
            return {**identity, "reason": reason, "actor": workflow.actor,
                    "withdrawn_at": workflow.repo.now()}

        return workflow.repo.command(idempotency_key=key, command_type=WITHDRAWN,
            aggregate_type="institution_commission_invoice_draft",
            payload={**identity, "reason":reason}, actor_user_id=workflow.actor, operation=operation)


def approval(invoice):
    saved = _event(invoice.connection, REVIEWED, invoice.draft)
    if saved and saved["preview_token"] == invoice.preview_token():
        return saved
    return None


def review(invoice, token, key):
    if not can_confirm_coe(invoice.connection, invoice.actor):
        raise PermissionError("仅指定佣金核对账号可以审核发票。")
    identity = _identity(invoice.draft)
    with invoice.repository.fee_write_transaction():
        def operation():
            if invoice.issued_uid() or withdrawal(invoice.connection, invoice.draft):
                raise ValueError("该草稿已签发或已撤回。")
            invoice._validate_draft(token, None)
            if invoice.contract.target == TARGET:
                stage = invoice.act_stage()
                if stage["initial"] and (not stage["confirmation"] or not stage["confirmation"]["gross_cents"]):
                    raise ValueError("请先核对 ACT 书面确认金额。")
            from revenue.authority_formal import _today

            totals, lines, (_, template, profile) = invoice._render("DRAFT", _today())
            return {**identity, "review_uid": new_uid("commission-invoice-review"), "preview_token": token, "review_actor": invoice.actor,
                    "reviewed_at": invoice.repository.now(), "template_uid": template, "profile_uid": profile,
                    "payer_id": invoice.entity_id, "terms_revision": invoice.draft["terms_revision"],
                    "lines": [{field: row.get(field) for field in (
                        "uid", "student_id", "component_uid", "academic_period", "commission_year",
                        "instalment_no", "rate_basis_points", "commission_band", "net_cents",
                        "gst_cents", "gross_cents",
                    )} for row in lines], **totals}
        return invoice.repository.command(idempotency_key=key, command_type=REVIEWED,
            aggregate_type="institution_commission_invoice_draft",
            payload={**identity, "preview_token":token}, actor_user_id=invoice.actor, operation=operation)


def require_approval(invoice, token):
    saved = approval(invoice)
    if (not can_confirm_coe(invoice.connection, invoice.actor) or not saved
            or saved["review_actor"] != invoice.actor or saved["preview_token"] != token):
        raise ValueError("请由指定佣金核对账号重新审核当前发票版本后签发。")
    return saved
