"""Append-only adjustments for AAIE-issued school commission invoices."""
from collections import defaultdict
from hashlib import sha256
import json
import re
from pathlib import Path
from urllib.parse import urlencode

from revenue.invoice_templates import (
    current_invoice_template_revisions, financial_profile, invoice_template_context, render_with_active_template,
)
from revenue.repository import canonical_json, new_uid
from revenue.school_commencement import can_confirm_coe
from revenue.services import RevenueService
from revenue.toorak_settlement import FORMAL_DELIVERY, _allocated_payments, _today

ROOT = "/revenue/school-commission-corrections"
APPROVED = "school_commission_correction_approved"
POSTED = "school_commission_correction_posted"
DOCUMENT = "school_commission_correction_pdf"
MODES = {"void": "作废", "credit": "Credit Note", "replace": "重开", "increase": "补差发票"}
DECREASE = {"void", "credit"}


def href(invoice, **query):
    return ROOT + "?" + urlencode({"invoice": invoice, **query})


def adjustments(db, invoice, *, through=None):
    return [json.loads(row[0]) for row in db.execute(
        """SELECT after_json FROM revenue_audit_events
           WHERE action=? AND json_extract(after_json,'$.invoice')=?
             AND (? IS NULL OR json_extract(after_json,'$.day')<=?) ORDER BY id""",
        (POSTED, invoice, through, through),
    )]


def line_deltas(events):
    result = defaultdict(lambda: [0, 0])
    for event in events:
        sign = -1 if event["mode"] in DECREASE else 1
        for line in event["lines"]:
            values = result[line["line"]]
            values[0] += sign * line["net"]
            values[1] += sign * line["gst"]
    return result


def has_adjustment(db, invoice):
    return bool(db.execute(
        """SELECT 1 FROM revenue_audit_events
           WHERE action=? AND json_extract(after_json,'$.invoice')=? LIMIT 1""",
        (POSTED, invoice),
    ).fetchone())


def _short(value, label, limit=200):
    value = str(value or "").strip()
    if not value or len(value) > limit:
        raise ValueError(f"请填写{label}（最多 {limit} 字）。")
    return value


def _amount(value):
    if value in ("", None):
        return 0
    if not re.fullmatch(r"[0-9]{1,9}(?:\.[0-9]{1,2})?", str(value)):
        raise ValueError("请输入有效的 AUD 金额，最多两位小数。")
    whole, _, cents = str(value).partition(".")
    return int(whole) * 100 + int(cents.ljust(2, "0"))


class SchoolInvoiceCorrections:
    def __init__(self, repo, actor, pilot, invoice_uid):
        if not can_confirm_coe(repo.connection, actor):
            raise PermissionError("仅 sonnyz 可以操作学校佣金更正。")
        from revenue.school_commission_settlement import SchoolCommissionSettlement

        base = SchoolCommissionSettlement(repo, actor, pilot.simulation, "invoice", invoice_uid)
        self.repo, self.db, self.actor = repo, repo.connection, actor
        self.service = RevenueService(repo)
        self.pilot = pilot
        self.invoice_uid = invoice_uid
        self.original = dict(base._invoice(invoice_uid))
        self.issue = json.loads(self.original["after_json"])
        self.lines = [dict(row) for row in self.db.execute(
            "SELECT * FROM revenue_invoice_lines WHERE invoice_id=? ORDER BY sort_order,id",
            (self.original["id"],),
        )]
        if not self.lines or any(
            sum(line[field] for line in self.lines) != self.original[field]
            for field in ("net_cents", "gst_cents", "gross_cents")
        ):
            raise ValueError("原票总额与明细不一致，请先核对原件。")

    def state(self):
        records = adjustments(self.db, self.invoice_uid)
        deltas = line_deltas(records)
        payments = _allocated_payments(self.db, [line["id"] for line in self.lines])
        allocated = defaultdict(int)
        for payment in payments:
            allocated[payment["invoice_line_uid"]] += payment["invoice_cents"]
        current = [{
            **line,
            "net": line["net_cents"] + deltas[line["uid"]][0],
            "gst": line["gst_cents"] + deltas[line["uid"]][1],
            "paid": allocated[line["uid"]],
        } for line in self.lines]
        delivery_or_mail = bool(self.db.execute(
            """SELECT 1 FROM revenue_audit_events
                WHERE action IN (?,?,?)
                  AND (json_extract(after_json,'$.invoice_uid')=? OR aggregate_uid=?) LIMIT 1""",
            (FORMAL_DELIVERY, "school_invoice_test_mail_queued", "school_invoice_test_mail_attempted",
             self.invoice_uid, self.invoice_uid),
        ).fetchone())
        values = [self.invoice_uid, [event["uid"] for event in records],
                  [(p["allocation_uid"],p["invoice_cents"]) for p in payments], delivery_or_mail]
        return current, records, payments, delivery_or_mail, sha256(canonical_json(values).encode()).hexdigest()

    def _validate(self, mode, form, state):
        current, records, payments, delivered, revision = state
        self._require_no_sending()
        if form.get("revision") != revision:
            raise ValueError("发票、到账或发送状态已变更，请刷新后重新审核。")
        if mode == "void" and (records or payments or delivered or form.get("internal_only") != "1"):
            raise ValueError("直接作废须无发送或到账记录，并确认原件未对外提供、未申报。")
        if mode in {"replace", "increase"}:
            closed = all(line["net"] == line["gst"] == 0 for line in current)
            if mode == "replace" and (not records or not closed):
                raise ValueError("请先完成原票全额冲回，再审核重开。")
            if mode == "increase" and closed:
                raise ValueError("已全额冲回的发票请通过重开处理。")
            if payments and form.get("keep_paid") != "1":
                raise ValueError("请确认将原到账留在同付款主体、同一期次的结算记录上。")
        result = []
        for line in current:
            uid = line["uid"]
            if mode == "void":
                net, gst = line["net"], line["gst"]
            else:
                net, gst = _amount(form.get("net_" + uid)), _amount(form.get("gst_" + uid))
            if mode in DECREASE and (net > line["net"] or gst > line["gst"]):
                raise ValueError("冲回不得超过该学生期次的剩余未税额或 GST。")
            if net or gst:
                result.append({"line": uid, "net": net, "gst": gst})
        if not result:
            raise ValueError("请填写至少一条调整金额。")
        return result

    def _approval(self, uid):
        row = self.db.execute(
            """SELECT after_json FROM revenue_audit_events WHERE action=? AND aggregate_uid=?
               AND json_extract(after_json,'$.invoice')=?""",
            (APPROVED, uid, self.invoice_uid),
        ).fetchone()
        if not row:
            raise LookupError("找不到审核记录。")
        return json.loads(row[0])

    def review(self, form):
        mode = form.get("mode")
        if mode not in MODES or form.get("reviewed") != "1":
            raise ValueError("请选择操作并确认已核对凭证。")
        payload = {
            "invoice": self.invoice_uid, "mode": mode, "revision": form.get("revision"),
            "reason": _short(form.get("reason"),"更正原因",600),
            "evidence": _short(form.get("evidence"),"凭证或校方确认编号",400),
        }
        key = _short(form.get("idempotency_key"),"提交编号")
        with self.repo.fee_write_transaction():
            self._require_owner()
            lines = self._validate(mode, form, self.state())
            record = {**payload, "lines": lines, "actor": self.actor, "template_basis": self._template_basis(),
                      "confirmed_internal": mode == "void", "confirmed_cash": form.get("keep_paid") == "1"}
            return self.repo.command(idempotency_key="school-invoice-adjustment-review:" + key,
                command_type=APPROVED, aggregate_type="school_invoice_correction_review", payload=record,
                actor_user_id=self.actor, operation=lambda: {**record, "uid":new_uid("school-adjustment-review")})

    def _require_owner(self):
        if not can_confirm_coe(self.db, self.actor):
            raise PermissionError("仅 sonnyz 可以操作学校佣金更正。")

    def _read_document(self, document_uid):
        from revenue.data_invoice_storage import read_invoice_pdf
        from revenue.storage_locations import resolve_location

        doc = self.repo.require_by_uid("revenue_documents", document_uid)
        location = resolve_location(doc, lambda sql, args=(): list(self.db.execute(sql, args)))
        return read_invoice_pdf(Path(location), doc["sha256"], doc["size_bytes"])

    def document(self, uid):
        original = self.issue["document_uid"]
        if uid != original and uid not in {event["document_uid"] for event in adjustments(self.db, self.invoice_uid)}:
            raise LookupError("找不到本发票的归档文件。")
        return self._read_document(uid)

    def _template_selection(self):
        state = self.issue.get("state")
        target = tuple(self.issue.get("target") or (
            ("authority",state) if state else ("school",self.issue.get("school_id") or self.pilot.school_id)
        ))
        payer = self.original["revenue_entity_id"]
        _, payer_profile = financial_profile(self.db,formal=True,entity_id=payer,simulation=self.pilot.simulation)
        issuer = payer if payer_profile and state != "ACT" else self.pilot.entity_id or payer
        return {"formal":True,"simulation":self.pilot.simulation,"entity_id":payer,
                "issuer_profile_entity_id":issuer,**invoice_template_context(self.pilot,target)}

    def _template_basis(self):
        return list(current_invoice_template_revisions(self.db,include_billing=True,**self._template_selection()))

    def _itemized(self, review, current):
        amounts = {line["line"]:line for line in review["lines"]}
        lines = [{**line,"net_cents":amounts[line["uid"]]["net"],"gst_cents":amounts[line["uid"]]["gst"],
                  "gross_cents":amounts[line["uid"]]["net"]+amounts[line["uid"]]["gst"]}
                 for line in current if line["uid"] in amounts]
        totals = {field:sum(line[field] for line in lines) for field in ("net_cents","gst_cents","gross_cents")}
        return lines, totals

    def _pdf(self, review, number, lines, totals, day):
        from revenue.invoice_billing_details import bill_to_fields

        mode = review["mode"]
        state = self.issue.get("state")
        is_credit = mode in DECREASE
        deadline = None if is_credit else self._contract_deadline()
        if deadline and day > deadline:
            raise ValueError("已超过原合同收件期限，请先核对校方书面凭证。")
        due = deadline if state == "ACT" else None
        original_number = self.original["invoice_number"]
        title = {"credit":"Credit Note / Adjustment Note","void":"Void record"}.get(mode, "Tax Invoice")
        note = (f"Original invoice {original_number} ({self.original['issue_date']}). "
                f"Evidence: {review['evidence']}. Reason: {review['reason']}")
        snapshot = {**totals,"bill_to":self.original["legal_name"],"document_number":number,
                    "invoice_title":title,"issue_date":day,"draft_notice":number=="DRAFT",
                    "invoice_bill_to":self.issue.get("invoice_bill_to") or
                        bill_to_fields(self.db,self.original["revenue_entity_id"],self.pilot.simulation),
                    "lines":lines,"customer_note":note,"due_date":due,
                    "payment_terms":"No payment is requested by this document." if is_credit else
                        (f"ACT payable on receipt, no later than {due}." if state=="ACT" else
                         "Original contract receipt deadlines apply. Confirm the corrected invoice receipt."),
                    "hide_payment_amounts":is_credit}
        return render_with_active_template(self.db,snapshot,**self._template_selection())

    def preview(self, approval_uid):
        review = self._approval(approval_uid)
        current, _, _, _, revision = self.state()
        if review["revision"] != revision or review["template_basis"] != self._template_basis():
            raise ValueError("发票或开票资料已变化，请重新审核。")
        lines, totals = self._itemized(review,current)
        return self._pdf(review,"DRAFT",lines,totals,_today())[0]

    def _archive(self, review, number, lines, totals, day):
        from revenue.data_invoice_storage import configured_invoice_store
        from revenue.secure_storage import StorageUnavailable

        self._read_document(self.issue["document_uid"])
        pdf, template, profile = self._pdf(review,number,lines,totals,day)
        store = configured_invoice_store()
        if store is None:
            raise StorageUnavailable()
        doc = self.service.register_document(DOCUMENT,str(store.write(pdf)),sha256(pdf).hexdigest(),
                                             "application/pdf",len(pdf),"generated",self.actor,
                                             "school-adjustment-pdf:"+review["uid"])
        return doc, template, profile

    def post(self, approval_uid):
        approval_uid = _short(approval_uid,"审核编号")
        with self.repo.fee_write_transaction():
            self._require_owner()
            review = self._approval(approval_uid)
            return self.repo.command(idempotency_key="school-invoice-adjustment-post:" + approval_uid,
                command_type=POSTED, aggregate_type="school_invoice_correction",
                payload={"approval": approval_uid,"invoice":self.invoice_uid}, actor_user_id=self.actor,
                operation=lambda: self._post(review))

    def _require_no_sending(self):
        if self.db.execute(
            """SELECT 1 FROM revenue_outbox_events WHERE last_error_code IN ('smtp_inflight','smtp_uncertain')
                AND (aggregate_uid=? OR json_extract(payload_json,'$.invoice_uid')=?) LIMIT 1""",
            (self.invoice_uid,self.invoice_uid),
        ).fetchone():
            raise ValueError("原票邮件发送结果待核对，请先核实投递状态。")

    def _post(self, review):
        self._require_no_sending()
        current, _, payments, _, revision = self.state()
        if (review["actor"] != self.actor or review["revision"] != revision
                or review["template_basis"] != self._template_basis()):
            raise ValueError("发票、到账或开票资料已变更，请重新审核。")
        mode = review["mode"]
        lines, totals = self._itemized(review,current)
        day = _today()
        kind, prefix = ("credit_note","SCN") if mode=="credit" else (
            ("direct_commission_invoice","COM") if mode!="void" else ("school_commission_void","VOID")
        )
        sequence = {"COM":"school_commission_invoice","SCN":"school_commission_credit_note",
                    "VOID":"school_commission_void"}[prefix]
        number = self.service._next_number(sequence,prefix,int(day[:4]))
        while self.db.execute("SELECT 1 FROM revenue_invoices WHERE invoice_number=?",(number,)).fetchone():
            number = self.service._next_number(sequence,prefix,int(day[:4]))
        doc, template, profile = self._archive(review,number,lines,totals,day)
        uid = new_uid("school-adjustment")
        if mode != "void":
            invoice_id = self.db.execute(
                """INSERT INTO revenue_invoices(uid,document_kind,invoice_number,revenue_entity_id,
                     issue_date,currency_code,net_cents,gst_cents,gross_cents,status,correction_of_invoice_id,
                     document_id,issued_by,issued_at,created_at)
                   VALUES(?,?,?,?,?,'AUD',?,?,?,'issued',?,?,?,?,?) RETURNING id""",
                (uid,kind,number,self.original["revenue_entity_id"],day,*totals.values(),self.original["id"],
                 doc["id"],self.actor,self.repo.now(),self.repo.now()),
            ).fetchone()[0]
            self.db.executemany(
                """INSERT INTO revenue_invoice_lines(uid,invoice_id,source_kind,source_uid,student_id,
                    description,net_cents,gst_cents,gross_cents,sort_order) VALUES(?,?,'school_invoice_correction',?,?,?,?,?,?,?)""",
                [(new_uid("invoice-line"),invoice_id,line["uid"],line["student_id"],line["description"],
                  line["net_cents"],line["gst_cents"],line["gross_cents"],index) for index,line in enumerate(lines)],
            )
        for key, account in (("net_cents","CommissionRevenue"),("gst_cents","GSTPayable")):
            if totals[key]:
                debit, credit = (account,"CommissionReceivable") if mode in DECREASE else ("CommissionReceivable",account)
                self.service.append_balanced_ledger_event("adjustment", "school_invoice_correction",
                                                            uid,totals[key],debit,credit,self.actor,None)
        return {**review, **totals, "uid":uid, "approval":review["uid"], "day":day,"number":number,
                "template_uid":template,"profile_uid":profile,"original_number":self.original["invoice_number"],
                "document_uid":doc["uid"],"sha256":doc["sha256"],
                "original_document_uid": self.issue["document_uid"],
                "before": [{"line":line["uid"],"net":line["net"],"gst":line["gst"],"paid":line["paid"]} for line in current],
                "payment_uids":sorted({row["uid"] for row in payments})}

    def _contract_deadline(self):
        from revenue.act_invoice import commencement_deadline
        from revenue.institution_commission_draft import DRAFT, DRAFT_REPREVIEWED

        if self.issue.get("state") == "ACT":
            deadline = self.issue.get("act_commencement_deadline")
            if not deadline:
                raise ValueError("缺 ACT 原最终发票的最迟付款日，请先核对原发票。")
            return deadline
        if self.issue.get("target") != ["school",854]:
            return None
        original = self.db.execute(
            """SELECT after_json FROM revenue_audit_events WHERE aggregate_uid=? AND action IN (?,?)
               AND occurred_at<=? ORDER BY id DESC LIMIT 1""",
            (self.issue.get("draft_uid"),DRAFT,DRAFT_REPREVIEWED,self.original["issued_at"]),
        ).fetchone()
        if not original:
            raise ValueError("缺 Peninsula 原票学生期次资料，请先核对。")
        lines = json.loads(original[0])["lines"]
        deadline = commencement_deadline(self.db,(line["component_uid"] for line in lines),
                                         issued_at=self.original["issued_at"])
        if not deadline:
            raise ValueError("缺 Peninsula 原票实际开课日期，请先核对合同期限。")
        return deadline

    def confirm_receipt(self, form):
        from datetime import date, timedelta
        from revenue.toorak_settlement import _audit_record

        received = _short(form.get("received_on"), "更正发票收件日",10)
        try:
            day = date.fromisoformat(received)
        except ValueError:
            raise ValueError("请输入有效的收件日期。") from None
        if day.isoformat() != received or received > _today() or form.get("reviewed") != "1":
            raise ValueError("请核对已发生的有效收件日期。")
        evidence = _short(form.get("evidence"),"校方收件凭证编号",400)
        key = _short(form.get("idempotency_key"),"提交编号")
        with self.repo.fee_write_transaction():
            self._require_owner()
            _, events, _, _, revision = self.state()
            latest = active_issued(events)
            if not latest or latest["uid"] != form.get("document") or revision != form.get("revision"):
                raise ValueError("更正单据已变更，请刷新后核对。")
            if received < latest["day"]:
                raise ValueError("更正发票收件日不得早于签发日。")
            prior = _audit_record(self.db,FORMAL_DELIVERY,self.invoice_uid)
            old_due = self.original["due_date"] or (prior or {}).get("due_date")
            deadline = self._contract_deadline()
            if self.issue.get("state") == "ACT":
                if not deadline or received > deadline:
                    raise ValueError("ACT 最终发票收件须在原开课后 12 个月期限内。")
                due = min(received,deadline)
            else:
                if deadline and received > deadline:
                    raise ValueError("更正后收件日期超过原合同期限，请先核对。")
                term_days = (prior or {}).get("term_days",self.issue.get("payment_days"))
                if term_days is None and self.original["due_date"]:
                    term_days = (date.fromisoformat(self.original["due_date"])
                                 - date.fromisoformat(self.original["issue_date"])).days
                if term_days not in (0,7,15,30):
                    raise ValueError("缺原票收件或付款期限，请先核对原发票及合同。")
                due = (day+timedelta(days=term_days)).isoformat()
            payload = {"invoice":self.invoice_uid,"document":latest["uid"],"received_on":received,
                       "due_date":min(due,old_due) if old_due else due,"evidence":evidence}
            return self.repo.command(idempotency_key="school-adjustment-receipt:"+latest["uid"],
                command_type=RECEIPT,aggregate_type="school_invoice_correction_receipt",payload=payload,
                actor_user_id=self.actor,operation=lambda: {**payload,"uid":new_uid("school-adjustment-receipt")})


RECEIPT = "school_commission_correction_receipt_confirmed"


def active_issued(events):
    return next((event for event in reversed(events) if event["mode"] in ("replace","increase")),None)


def adjustment_delivery(db, events):
    latest = active_issued(events)
    if latest:
        row = db.execute(
            """SELECT after_json FROM revenue_audit_events WHERE action=?
                AND json_extract(after_json,'$.document')=? ORDER BY id DESC LIMIT 1""",
            (RECEIPT,latest["uid"]),
        ).fetchone()
        return json.loads(row[0]) if row else None
    return None
