"""ACT's initial assessment and agreed final commission amount."""
from calendar import monthrange
from datetime import date
from hashlib import sha256
import json

from revenue.money import gst_from_inclusive
from revenue.repository import canonical_json

INITIAL = "act_commission_initial_invoice_recorded"
CONFIRMED = "act_commission_amount_agreed"
INITIAL_DOCUMENT = "act_commission_initial_invoice"
FINAL_ISSUED = "authority_commission_invoice_issued"
TARGET = ("authority", "ACT")
PAYMENT_TERMS = "Payable on receipt of the Final Invoice and within 12 months of the accepted student's commencement."
PAYMENT_TERMS_ZH = "收到最终发票当日付款，最迟不得超过学生实际开学日起 12 个月（附表 1 第 4(3) 项）。"
INITIAL_TERMS = "ACT assessment only. No payment is due on this Initial Invoice."
_TOTALS = ("net_cents", "gst_cents", "gross_cents")


def _digest(value):
    return sha256(canonical_json(value).encode()).hexdigest()


def commencement_deadline(connection, component_uids, *, issued_at=None):
    """The earliest anniversary across all components with a payable balance."""
    deadlines = []
    for uid in sorted(set(component_uids)):
        if issued_at is None:
            fact = connection.execute(
                """SELECT f.actual_commencement_date
                   FROM revenue_commencement_facts f JOIN revenue_enrolment_components c
                     ON c.id=f.enrolment_component_id
                   WHERE c.uid=? AND f.status='confirmed'""", (uid,),
            ).fetchone()
        else:
            # A legacy issue without a deadline snapshot may use a commencement
            # fact confirmed by issuance. A later correction cannot move its deadline.
            fact = connection.execute(
                """SELECT f.actual_commencement_date
                   FROM revenue_commencement_facts f JOIN revenue_enrolment_components c
                     ON c.id=f.enrolment_component_id
                   WHERE c.uid=? AND f.status IN ('confirmed','superseded')
                     AND coalesce(f.confirmed_at,f.created_at)<=?
                   ORDER BY coalesce(f.confirmed_at,f.created_at) DESC,f.id DESC LIMIT 1""", (uid, issued_at),
            ).fetchone()
        if not fact:
            return None
        began = date.fromisoformat(fact[0])
        year = began.year + 1
        deadlines.append(date(year, began.month, min(began.day, monthrange(year, began.month)[1])))
    return min(deadlines).isoformat() if deadlines else None


def final_receipt_terms(connection, invoice_uid, received_on):
    """Read signed Final Invoice facts and project dates without changing issued records."""
    issue = connection.execute(
        """SELECT after_json FROM revenue_audit_events
           WHERE action=? AND aggregate_type='invoice' AND aggregate_uid=?
             AND json_extract(after_json,'$.state')='ACT'
             AND json_extract(after_json,'$.act_confirmation_revision') IS NOT NULL
           ORDER BY id DESC LIMIT 1""", (FINAL_ISSUED, invoice_uid),
    ).fetchone()
    if not issue:
        return None
    snapshot = json.loads(issue[0])
    deadline = snapshot.get("act_commencement_deadline")
    if not deadline:
        from revenue.institution_commission_draft import DRAFT, DRAFT_REPREVIEWED

        legacy = connection.execute(
            """SELECT i.issued_at, a.after_json FROM revenue_invoices i
               JOIN revenue_audit_events a ON a.aggregate_uid=? AND a.action IN (?,?)
               WHERE i.uid=? AND a.occurred_at<=i.issued_at
               ORDER BY a.id DESC LIMIT 1""",
            (snapshot["draft_uid"], DRAFT, DRAFT_REPREVIEWED, invoice_uid),
        ).fetchone()
        if legacy:
            draft = json.loads(legacy[1])
            confirmation = stage_for(connection, draft)["confirmation"]
            if confirmation and confirmation["revision"] == snapshot["act_confirmation_revision"]:
                deadline = commencement_deadline(
                    connection, (line["component_uid"] for line in confirmation["lines"] if line["gross_cents"]),
                    issued_at=legacy[0],
                )
    return {"act_commencement_deadline": deadline,
            "act_receipt_after_deadline": received_on > deadline if received_on and deadline else None,
            "due_date": min(received_on, deadline) if received_on and deadline else None}


def stage_for(connection, draft):
    stage = {"initial": None, "confirmation": None}
    for action, raw in connection.execute(
        """SELECT action,after_json FROM revenue_audit_events
           WHERE aggregate_uid=? AND action IN (?,?)
             AND json_extract(after_json,'$.contract_uid')=?
             AND json_extract(after_json,'$.simulation')=?
           ORDER BY id""",
        (draft["uid"], INITIAL, CONFIRMED, draft["contract_draft_uid"], int(draft["simulation"])),
    ):
        stage["initial" if action == INITIAL else "confirmation"] = json.loads(raw)
    return stage


class ActInvoiceStages:
    def __init__(self, invoice):
        self.invoice = invoice

    @property
    def draft(self):
        return self.invoice.draft

    def stage(self):
        return stage_for(self.invoice.connection, self.draft)

    def _identity(self):
        return {"uid": self.draft["uid"], "contract_uid": self.draft["contract_draft_uid"],
                "simulation": self.draft["simulation"]}

    def record_initial(self, token, key, issue_date, *, audited_review=False):
        invoice = self.invoice
        identity = self._identity()

        def operation():
            if self.stage()["initial"] or invoice.issued_uid():
                raise ValueError("初始发票已登记，或这张发票已签发。")
            invoice._validate_draft(token, issue_date)
            review = {}
            if audited_review:
                from revenue.commission_invoice_review import require_approval

                review["review_uid"] = require_approval(invoice, token)["review_uid"]
            number = invoice.service._next_number(INITIAL_DOCUMENT, "ACT-INITIAL", int(issue_date[:4]))
            totals, _, (pdf, template_uid, profile_uid) = invoice._render(number, issue_date)
            document = invoice._archive_pdf(INITIAL_DOCUMENT, pdf, f"act-initial-pdf:{self.draft['uid']}")
            return {**identity, **totals, **review, "number": number, "issue_date": issue_date,
                    "payer_id": invoice.entity_id,
                    "document_uid": document["uid"], "sha256": document["sha256"],
                    "template_uid": template_uid, "profile_uid": profile_uid,
                    "draft_digest": _digest(self.draft)}

        return invoice.repository.command(
            idempotency_key=key, command_type=INITIAL,
            aggregate_type="act_commission_invoice_draft", payload={**identity, "preview": token},
            actor_user_id=invoice.actor, operation=operation,
        )

    def confirm_amounts(self, amounts, reference, reasons, agreed, key):
        invoice = self.invoice
        identity = self._identity()
        if agreed is not True:
            raise ValueError("请确认已同意教育局核定金额。")
        if not isinstance(reference, str) or not 0 < len(reference.strip()) <= 240:
            raise ValueError("请填写教育局书面确认的编号或凭证来源。")
        reference = reference.strip()
        original = {line["uid"]: line for line in self.draft["lines"]}
        if (not isinstance(amounts, dict) or amounts.keys() != original.keys()
                or any(type(cents) is not int or not 0 <= cents <= 99_999_999_999
                       for cents in amounts.values())):
            raise ValueError("请逐行填写教育局确认的含税 AUD 金额。")
        if isinstance(reasons, str):
            reasons = {uid: reasons for uid in original if original[uid]["gross_cents"] != amounts[uid]}
        if (not isinstance(reasons, dict) or not reasons.keys() <= original.keys()
                or any(not isinstance(reason, str) or len(reason.strip()) > 600 for reason in reasons.values())):
            raise ValueError("请填写各项差额原因，每项最多 600 字。")
        reasons = {uid: reason.strip() for uid, reason in reasons.items()}
        changed = {uid for uid, line in original.items() if line["gross_cents"] != amounts[uid]}
        if any(not reasons.get(uid) for uid in changed):
            raise ValueError("教育局核定金额有差额时，请填写每条明细的原因。")

        def operation():
            stage = self.stage()
            initial = stage["initial"]
            if not initial:
                raise ValueError("请先登记 ACT 初始发票。")
            if stage["confirmation"] or invoice.issued_uid():
                raise ValueError("ACT 核定金额已同意，请保留原审核记录。")
            if initial["draft_digest"] != _digest(self.draft):
                raise ValueError("初始发票资料已变更，请重新核对。")
            terms = invoice._validate_live_draft()

            taxable = terms.get("gst") in {"exclusive", "inclusive"}
            lines = []
            for uid, line in original.items():
                gross = amounts[uid]
                net, gst = gst_from_inclusive(gross, 1000) if taxable else (gross, 0)
                lines.append({**line, "net_cents": net, "gst_cents": gst, "gross_cents": gross,
                              "initial_amounts": {field: line[field] for field in _TOTALS},
                              "act_adjustment_reason": reasons.get(uid, "")})
            totals = {field: sum(line[field] for line in lines) for field in _TOTALS}
            value = {**identity, **totals, "lines": lines, "reference": reference, "agreed": True,
                     "initial_number": initial["number"], "initial_sha256": initial["sha256"],
                     "draft_digest": initial["draft_digest"]}
            return {**value, "revision": _digest(value)}

        with invoice.repository.fee_write_transaction():
            return invoice.repository.command(
                idempotency_key=key, command_type=CONFIRMED, aggregate_type="act_commission_invoice_draft",
                payload={**identity, "amounts": amounts, "reference": reference, "reasons": reasons, "agreed": agreed},
                actor_user_id=invoice.actor, operation=operation,
            )

    def final_draft(self):
        stage = self.stage()
        confirmation = stage["confirmation"]
        if not confirmation:
            return None
        if (not stage["initial"] or confirmation["initial_sha256"] != stage["initial"]["sha256"]
                or confirmation["draft_digest"] != _digest(self.draft)):
            raise ValueError("ACT 初始发票与核定金额的记录不一致，请重新核对。")
        return {**self.draft, **{field: confirmation[field] for field in _TOTALS}, "lines": confirmation["lines"]}

    def require_final(self):
        stage = self.stage()
        if not stage["initial"]:
            raise ValueError("请先登记 ACT 初始发票。")
        if not stage["confirmation"]:
            raise ValueError("请先记录并同意 ACT 教育局确认金额。")
        if not self.final_draft()["gross_cents"]:
            raise ValueError("ACT 教育局核定金额为零，无需签发最终发票。")
