"""Evidence-backed school commission bank movements and allocations."""

from datetime import date
from hashlib import sha256
import json

from revenue.invoice_templates import FORMAL_INVOICE_KIND
from revenue.repository import canonical_json, new_uid
from revenue.school_commencement import can_confirm_coe
from revenue.school_commission_history import historical_bank, reference_key
from revenue.school_invoice_mail import ISSUE_ACTIONS
from revenue.services import RevenueService
from revenue.toorak_settlement import FORMAL_DELIVERY, _today
from revenue.vic_rcti import PAYMENT

ROOT = "/revenue/school-commission-settlement"
BANK = "school_commission_bank_receipt_recorded"
RETURN = "school_commission_bank_return_recorded"
ALLOCATE = "school_commission_bank_receipt_allocated"
RECONCILE = "school_commission_settlement_reconciled"
DIFFERENCE = "school_commission_settlement_difference_reviewed"
EVIDENCE = "school_commission_bank_evidence"
UNAPPLIED = "SchoolCommissionUnallocated"
RECEIVABLE = "CommissionReceivable"


def _key(value):
    return sha256(canonical_json(value).encode()).hexdigest()


def _text(value, label, limit=200):
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > limit:
        raise ValueError(f"请填写有效的{label}。")
    return value.strip()


def _day(value):
    try:
        day = date.fromisoformat(value).isoformat()
    except (TypeError, ValueError):
        raise ValueError("请填写有效的银行交易日期。") from None
    if day > _today():
        raise ValueError("银行交易日期不能晚于今天。")
    return day


def _cents(amount):
    if type(amount) is not int or not 0 < amount <= 99999999999:
        raise ValueError("请输入有效的正数 AUD 金额。")
    return amount


def settlement_revision(payments):
    return _key(sorted((row["allocation_uid"],row["invoice_cents"]) for row in payments))


def current_invoice_reconciliation(db, invoice_uid, payments):
    row = db.execute("""SELECT after_json FROM revenue_audit_events
        WHERE action=? AND json_extract(after_json,'$.target_uid')=?
        AND json_extract(after_json,'$.target_kind')='invoice'
        ORDER BY id DESC LIMIT 1""",(RECONCILE,invoice_uid)).fetchone()
    record = json.loads(row[0]) if row else None
    if record and record["revision"] == invoice_settlement_revision(db,invoice_uid,payments):
        return record
    return None


def invoice_settlement_revision(db, invoice_uid, payments):
    from revenue.school_invoice_corrections import adjustments

    revision = settlement_revision(payments)
    events = adjustments(db, invoice_uid)
    return _key([revision, events[-1]["uid"]]) if events else revision


def vic_line_uid(rcti_uid, component_uid, period):
    return rcti_uid + ":" + _key((component_uid,period))


def vic_allocations(db, rcti_uid):
    return {row[0]:row[1] for row in db.execute(
        """SELECT a.statement_item_uid,sum(CASE p.payment_direction WHEN 'paid'
                                    THEN -a.allocated_cents ELSE a.allocated_cents END)
             FROM revenue_payment_allocations a JOIN revenue_payments p ON p.id=a.payment_id
            WHERE a.statement_item_uid LIKE ? AND p.status='confirmed'
              AND p.counterparty_kind='institution' GROUP BY a.statement_item_uid""", (rcti_uid+":%",),
    )}


def vic_payment_rows(db, rcti_uid):
    return [dict(row) for row in db.execute(
        """SELECT a.uid AS allocation_uid, a.statement_item_uid AS line_uid, CASE p.payment_direction WHEN 'paid'
                    THEN -a.allocated_cents ELSE a.allocated_cents END AS invoice_cents,
                    p.received_date,p.uid,p.external_reference
             FROM revenue_payment_allocations a JOIN revenue_payments p ON p.id=a.payment_id
            WHERE a.statement_item_uid LIKE ? AND p.status='confirmed' AND p.counterparty_kind='institution'
            ORDER BY a.id""",(rcti_uid+":%",),
    )]


def legacy_vic_bank(db, rcti_uid, *, include_adopted=False):
    from revenue.vic_rcti_reconciliation import RECEIPT_ACCOUNT, RECEIPT_KIND

    return [dict(row) for row in db.execute(
        """SELECT b.*,d.id AS receipt_id FROM revenue_vic_rcti_bank b
            LEFT JOIN revenue_documents d ON b.account=? AND d.document_kind=?
                     AND b.transaction_ref=CAST(d.id AS TEXT)
           WHERE b.rcti_uid=? AND (? OR NOT EXISTS (
              SELECT 1 FROM revenue_audit_events a WHERE a.action=?
                AND json_extract(a.after_json,'$.legacy_bank_uid')=b.uid
                AND json_extract(a.after_json,'$.simulation')=b.simulation))
           ORDER BY b.confirmed_at,b.uid""", (RECEIPT_ACCOUNT,RECEIPT_KIND,rcti_uid,int(include_adopted),BANK),
    )]


def vic_cash(db, rcti_uid, simulation):
    return db.execute(
        """SELECT coalesce(sum(CASE a.action WHEN ? THEN -p.amount_cents ELSE p.amount_cents END),0)
             FROM revenue_audit_events a JOIN revenue_payments p ON p.uid=a.aggregate_uid AND p.status='confirmed'
            WHERE a.action IN (?,?) AND json_extract(a.after_json,'$.scope')=?
              AND json_extract(a.after_json,'$.simulation')=?""",
        (RETURN,BANK,RETURN,"vic:"+rcti_uid,int(simulation)),
    ).fetchone()[0]


def check_bank_duplicate(db, simulation, account, reference, digest, *, legacy_uid=None, batch_source=False):
    from revenue.vic_rcti_reconciliation import RECEIPT_ACCOUNT, RECEIPT_KIND

    if historical_bank(db,simulation,reference=reference,digest=digest):
        raise ValueError("该银行流水或凭证已登记在历史佣金。")
    rows = db.execute(
        """SELECT a.after_json FROM revenue_audit_events a JOIN revenue_payments p ON p.uid=a.aggregate_uid
           WHERE a.action IN (?,?) AND json_extract(a.after_json,'$.simulation')=?""",
        (BANK,RETURN,int(simulation)),
    )
    for (raw,) in rows:
        existing = json.loads(raw)
        if (existing["account"], existing["reference"]) == (account, reference) or (
            existing["sha256"] == digest and not (batch_source and existing.get("batch_source_line"))
        ):
            raise ValueError("银行流水或凭证已登记，请查阅原记录。")
    # Older school receipts did not record the receiving account.
    legacy = db.execute(
        """SELECT p.external_reference,d.sha256 FROM revenue_payments p
            LEFT JOIN revenue_documents d ON d.id=p.evidence_document_id
           WHERE p.counterparty_kind='institution' AND NOT EXISTS (
             SELECT 1 FROM revenue_audit_events a WHERE a.aggregate_uid=p.uid AND a.action IN (?,?))""",(BANK,RETURN),
    )
    if any(sha==digest or reference_key(ref)==reference for ref,sha in legacy):
        raise ValueError("银行流水或凭证已用于旧学校佣金收款。")
    legacy_vic = db.execute(
        """SELECT b.account,b.transaction_ref,d.sha256 FROM revenue_vic_rcti_bank b
            LEFT JOIN revenue_documents d ON b.account=? AND d.document_kind=?
             AND b.transaction_ref=CAST(d.id AS TEXT) WHERE b.simulation=? AND b.uid<>?""",
        (RECEIPT_ACCOUNT,RECEIPT_KIND,int(simulation),legacy_uid or ""),
    )
    if any(sha==digest or not a.startswith("~") and reference_key(a)==account and reference_key(ref)==reference
           for a,ref,sha in legacy_vic):
        raise ValueError("银行流水或凭证已用于旧维州 RCTI 到账。")


class SchoolCommissionSettlement:
    def __init__(self, repo, actor, simulation, kind, target_uid):
        self.repo, self.db, self.actor = repo, repo.connection, actor
        self.simulation, self.kind, self.target_uid = bool(simulation), kind, target_uid
        if not can_confirm_coe(self.db, actor):
            raise PermissionError("仅指定佣金核对账号可登记、分配或核销到账。")
        self.service = RevenueService(repo)
        if kind == "invoice":
            target = self._invoice(target_uid)
            self.entity = target["revenue_entity_id"]
            self.name = target["legal_name"]
            self.scope = f"invoice:{self.entity}"
        elif kind == "vic":
            target = self._vic()
            self.entity = None
            self.name = json.loads(target["review_json"])["header"]["issuer"]
            self.scope = f"vic:{target_uid}"
        else:
            raise LookupError("请选择学校发票或维州 RCTI。")

    def _invoice(self, uid):
        invoice = self.db.execute(
            """SELECT i.*, e.legal_name, issuer.action,issuer.after_json
                 FROM revenue_invoices i JOIN revenue_entities e ON e.id=i.revenue_entity_id
                 JOIN revenue_documents d ON d.id=i.document_id
                 JOIN revenue_audit_events issuer ON issuer.aggregate_uid=i.uid AND issuer.action IN (?,?,?)
                WHERE i.uid=? AND i.status='issued' AND i.currency_code='AUD'
                  AND i.document_kind='direct_commission_invoice' AND d.document_kind=?
                  AND json_extract(issuer.after_json,'$.simulation')=?
                  AND json_extract(issuer.after_json,'$.document_uid')=d.uid
                  AND coalesce(json_extract(issuer.after_json,'$.sha256'),d.sha256)=d.sha256
                  AND (issuer.action<>? OR json_extract(issuer.after_json,'$.state') NOT IN ('VIC','NSW'))
                ORDER BY issuer.id DESC LIMIT 1""",
            (*ISSUE_ACTIONS,uid,FORMAL_INVOICE_KIND,int(self.simulation),ISSUE_ACTIONS[1]),
        ).fetchone()
        if not invoice:
            raise LookupError("找不到本环境已签发的机构佣金发票。")
        return invoice

    def _vic(self):
        row = self.db.execute(
            """SELECT r.* FROM revenue_vic_rcti r
                WHERE r.uid=? AND r.simulation=? AND EXISTS (
                  SELECT 1 FROM revenue_audit_events c WHERE c.aggregate_uid=r.contract_uid
                    AND c.action='institution_commission_terms_confirmed'
                    AND json_extract(c.after_json,'$.target[0]')='authority'
                    AND json_extract(c.after_json,'$.target[1]')='VIC'
                    AND json_extract(c.after_json,'$.payment_mode')=?)""",
            (self.target_uid,int(self.simulation),PAYMENT),
        ).fetchone()
        if not row:
            raise LookupError("找不到本环境维州 RCTI。")
        return row

    def _invoice_lines(self, uid):
        invoice = self._invoice(uid)
        if invoice["revenue_entity_id"] != self.entity:
            raise PermissionError("发票付款主体与银行交易不一致。")
        delivery = self.db.execute(
            """SELECT json_extract(after_json,'$.received_on') FROM revenue_audit_events
                WHERE action=? AND json_extract(after_json,'$.invoice_uid')=? ORDER BY id DESC LIMIT 1""",
            (FORMAL_DELIVERY,uid),
        ).fetchone()
        rows = self.db.execute(
            """SELECT l.id,l.uid,l.description,l.gross_cents,
                      coalesce(sum(CASE WHEN p.status='confirmed' AND p.counterparty_kind='institution'
                           THEN CASE p.payment_direction WHEN 'paid' THEN -a.allocated_cents ELSE a.allocated_cents END
                           ELSE 0 END),0) AS received
                 FROM revenue_invoice_lines l LEFT JOIN revenue_payment_allocations a ON a.invoice_line_id=l.id
                 LEFT JOIN revenue_payments p ON p.id=a.payment_id WHERE l.invoice_id=? GROUP BY l.id
                ORDER BY l.sort_order,l.id""",
            (invoice["id"],),
        )
        from revenue.school_invoice_corrections import active_issued, adjustment_delivery, adjustments, line_deltas

        events = adjustments(self.db, uid)
        deltas = line_deltas(events)
        latest = active_issued(events)
        if latest:
            confirmed = adjustment_delivery(self.db, events)
            delivery = (confirmed["received_on"],) if confirmed else None
        lines = [{**dict(line),"statement":uid,"number":latest["number"] if latest else invoice["invoice_number"],
                  "delivery":delivery[0] if delivery else None,
                  "target_kind":"invoice","balance":line["gross_cents"]-line["received"]} for line in rows]
        if not lines or sum(line["gross_cents"] for line in lines)!=invoice["gross_cents"]:
            raise ValueError("已签发发票的明细与总额不一致，请先核对原件。")
        for line in lines:
            delta = sum(deltas[line["uid"]])
            line["gross_cents"] += delta
            line["balance"] += delta
        return lines

    def _vic_lines(self):
        record = self._vic()
        if not record["details_confirmed"] or not record["confirmed_json"]:
            return []
        confirmed = json.loads(record["confirmed_json"])
        actual = vic_allocations(self.db,self.target_uid)
        rows = []
        for item in confirmed["comparison"]["lines"]:
            match = item["expected"]
            line = item["actual"]
            uid = vic_line_uid(self.target_uid,match["component_uid"],line["period"])
            received = actual.get(uid,0)
            rows.append({"id":None,"uid":uid,"statement":self.target_uid,"target_kind":"vic",
                         "number":confirmed["header"]["number"],"gross_cents":line["gross_cents"],
                         "description":" · ".join((match.get("student_name") or match["student_id"],str(line["period"]))),
                         "received":received,"balance":line["gross_cents"]-received,
                         "source_student_id": str(line.get("student_id") or match["student_id"]),
                         "component_uid": str(match["component_uid"]), "period": str(line["period"])})
        return rows

    def selected_lines(self):
        return self._invoice_lines(self.target_uid) if self.kind=="invoice" else self._vic_lines()

    def candidate_lines(self):
        if self.kind=="vic":
            return self._vic_lines()
        candidates = self.db.execute(
            """SELECT uid FROM revenue_invoices WHERE revenue_entity_id=? AND status='issued'
                AND document_kind='direct_commission_invoice' ORDER BY issue_date DESC,id DESC""",(self.entity,))
        lines = []
        for row in candidates:
            try:
                lines.extend(self._invoice_lines(row[0]))
            except LookupError:
                continue
        return lines

    def reference(self):
        if self.kind == "invoice":
            return self._invoice(self.target_uid)["invoice_number"]
        return json.loads(self._vic()["review_json"])["header"].get("number") or self.target_uid

    def _events(self, action):
        return [json.loads(row[0]) for row in self.db.execute(
            """SELECT after_json FROM revenue_audit_events WHERE action=?
                AND json_extract(after_json,'$.scope')=? AND json_extract(after_json,'$.simulation')=?
                ORDER BY id DESC""", (action,self.scope,int(self.simulation)),
        )]

    def _allocation_rows(self, payment_id):
        return list(self.db.execute(
            """SELECT coalesce(l.uid,a.statement_item_uid) AS line_uid, a.allocated_cents AS cents
                 FROM revenue_payment_allocations a LEFT JOIN revenue_invoice_lines l ON l.id=a.invoice_line_id
                WHERE a.payment_id=? ORDER BY a.id""",(payment_id,),
        ))

    def _receipts(self):
        returns = self._events(RETURN)
        for event in self._events(BANK):
            payment = self.repo.require_by_uid("revenue_payments",event["uid"])
            refunded = [row for row in returns if row["receipt_uid"]==event["uid"]]
            assigned = {}
            for line in self._allocation_rows(payment["id"]):
                assigned[line["line_uid"]] = assigned.get(line["line_uid"],0)+line["cents"]
            for row in refunded:
                for uid,cents in row["allocations"].items():
                    assigned[uid] -= cents
            unapplied = payment["amount_cents"]-payment["allocated_cents"]-sum(r["unallocated"] for r in refunded)
            yield {**event,"id":payment["id"],"allocated":assigned,"unapplied":unapplied,
                   "returns":refunded,"evidence_id":payment["evidence_document_id"]}

    def receipts(self):
        return list(self._receipts())

    def _receipt(self, uid):
        receipt = next((row for row in self._receipts() if row["uid"]==uid),None)
        if not receipt:
            raise LookupError("找不到本付款范围内的到账记录。")
        return receipt

    def _money_move(self, action, receipt_uid, amount, day, account, reference, proof, reason, allocations, key,
                    *, legacy_uid=None, batch_document=None, source_line=None):
        amount, day = _cents(amount), _day(day)
        if proof is None and batch_document is None:
            raise ValueError("请上传对应的银行交易凭证。")
        account = reference_key(_text(account,"收款账户标识",100))
        reference = reference_key(_text(reference,"银行交易流水号",100))
        if not account or not reference:
            raise ValueError("请填写有效的收款账户标识及流水号。")
        reason = _text(reason,"退款或追回原因",600) if action==RETURN else ""
        if not isinstance(allocations,dict):
            raise ValueError("到账分配格式有误。")
        digest = batch_document["sha256"] if batch_document else proof.sha256
        payload = {"scope":self.scope,"simulation":self.simulation,"account":account,"reference":reference,
                   "sha256":digest,"amount":amount,"day":day,"receipt_uid":receipt_uid,"reason":reason,
                   "allocations":allocations,"legacy_bank_uid":legacy_uid}

        if batch_document:
            payload["batch_source_line"] = source_line

        def operation():
            legacy_amount = 0
            if legacy_uid:
                legacy = next((row for row in self.legacy_bank() if row["uid"]==legacy_uid),None)
                if not legacy or (legacy["received_on"],legacy["cents"])!=(day,amount) or allocations:
                    raise ValueError("请按原登记日期、金额核对这笔维州旧流水，再另行分配。")
                legacy_amount = self.db.execute(
                    """SELECT coalesce(sum(credit_cents-debit_cents),0) FROM revenue_ledger_entries
                        WHERE source_kind='vic_rcti_bank' AND source_uid=? AND account_code='CommissionReceivable'""",
                    (legacy_uid,),
                ).fetchone()[0]
                if not 0<=legacy_amount<=amount:
                    raise ValueError("旧流水账簿余额异常，请先核对。")
            check_bank_duplicate(self.db, self.simulation, account, reference, digest,
                                 legacy_uid=legacy_uid, batch_source=bool(batch_document))
            lines = self._check_allocations(allocations,day,return_uid=receipt_uid)
            assigned = sum(allocations.values())
            if assigned>amount:
                raise ValueError("分配合计不能超过银行交易金额。")
            if receipt_uid:
                receipt = self._receipt(receipt_uid)
                if day<receipt["day"] or amount-assigned>receipt["unapplied"]:
                    raise ValueError("退款不得早于原到账，且未分配退款不得超过原款待分配余额。")
            document = batch_document or self.service.register_document(
                EVIDENCE,str(proof.path),proof.sha256,proof.mime_type,proof.size_bytes,"upload",self.actor,
                "school-cash-proof:"+_key((self.simulation,account,reference)),
            )
            uid = new_uid("school-bank")
            paid = action==RETURN
            payment_id = self.db.execute(
                """INSERT INTO revenue_payments(uid,payment_direction,counterparty_kind,revenue_entity_id,
                       external_reference,received_date,amount_cents,allocated_cents,currency_code,status,
                       evidence_document_id,confirmed_by,confirmed_at)
                   VALUES(?,?,'institution',?,?,?,?,?,'AUD','confirmed',?,?,?) RETURNING id""",
                (uid,"paid" if paid else "received",self.entity,reference,day,amount,assigned,
                 document["id"],self.actor,self.repo.now()),
            ).fetchone()[0]
            if not paid:
                if legacy_amount:
                    self._ledger("adjustment",uid,legacy_amount,RECEIVABLE,UNAPPLIED)
                if amount>legacy_amount:
                    self._ledger("received",uid,amount-legacy_amount,"Bank",UNAPPLIED)
            self._apply(payment_id,lines,allocations,paid)
            if paid:
                self._claim_payment_state([lines[u]["id"] for u in allocations if lines[u]["id"]],False)
                self._ledger("clawback" if reason.startswith("追回") else "refund",uid,amount,UNAPPLIED,"Bank")
            return {**payload,"uid":uid,"unallocated":amount-assigned,"document_uid":document["uid"],
                    "actor":self.actor,"recorded_at":self.repo.now()}

        with self.repo.fee_write_transaction():
            return self.repo.command(idempotency_key="school-bank-submit:"+_text(key,"提交编号",200),
                command_type=action,aggregate_type="school_commission_bank",payload=payload,
                actor_user_id=self.actor,operation=operation)

    def receive(self, amount, day, account, reference, proof, allocations, key):
        return self._money_move(BANK,None,amount,day,account,reference,proof,"",allocations,key)

    def receive_batch(self, amount, day, account, reference, document, allocations, key, *, source_line):
        from revenue.school_commission_batch import DOCUMENT

        stored = self.repo.require_by_uid("revenue_documents", document["uid"])
        if stored["document_kind"] != DOCUMENT or stored["mime_type"] != "text/csv" or source_line < 2:
            raise ValueError("批量入账须关联已保存的银行 CSV 原件及行号。")
        return self._money_move(BANK, None, amount, day, account, reference, None, "", allocations, key,
                                batch_document=stored, source_line=source_line)

    def legacy_bank(self):
        return legacy_vic_bank(self.db,self.target_uid) if self.kind=="vic" else []

    def adopt_vic(self, legacy_uid, amount, day, account, reference, proof, key):
        if self.kind!="vic" or not legacy_uid:
            raise ValueError("请选择需核对的维州 RCTI 旧流水。")
        return self._money_move(BANK,None,amount,day,account,reference,proof,"",{},key,legacy_uid=legacy_uid)

    def refund(self, receipt_uid, amount, day, account, reference, proof, kind, reason, allocations, key):
        if kind not in {"refund","clawback"}:
            raise ValueError("请选择退款或追回。")
        receipt_uid = _text(receipt_uid,"原到账记录",120)
        label = "退回：" if kind=="refund" else "追回："
        reason = label+_text(reason,"退款或追回原因",595)
        return self._money_move(RETURN,receipt_uid,amount,day,account,reference,proof,reason,allocations,key)

    def _check_allocations(self, allocations, day, *, return_uid=None):
        if not isinstance(allocations,dict) or len(allocations)>100:
            raise ValueError("请选择至多 100 条发票或 RCTI 明细。")
        if not allocations:
            return {}
        candidates = {line["uid"]:line for line in self.candidate_lines()}
        remaining = self._receipt(return_uid)["allocated"] if return_uid else {}
        # Legacy bank rows were posted directly to the statement; do not post the
        # same receivable again before those balances have been reviewed.
        if self.kind=="vic" and self.legacy_bank():
            raise ValueError("请先核对本 RCTI 的旧版整单到账，再分配学生期次。")
        for uid,cents in allocations.items():
            if uid not in candidates:
                raise ValueError("请选择已确认的同一付款主体明细。")
            line = candidates[uid]
            maximum = min(remaining.get(uid,0),line["received"]) if return_uid else line["balance"]
            if _cents(cents)>maximum:
                raise ValueError("分配超过该明细未收余额或原款可退余额。")
            if not return_uid and line["target_kind"]=="invoice" and (not line["delivery"] or day<line["delivery"]):
                raise ValueError("请先核对有效发票收件日期。银行交易日期不得早于收件日期。")
        return candidates

    def _claim_payment_state(self, line_ids, paid):
        if not line_ids:
            return
        marks = ",".join("?" for _ in line_ids)
        rows = self.db.execute(
            f"""SELECT DISTINCT i.id, i.commission_line_id FROM revenue_invoice_lines l
                 JOIN revenue_claims q ON l.source_kind='claim' AND l.source_uid=q.uid AND q.status='issued'
                 JOIN revenue_claim_allocations a ON a.claim_id=q.id
                 JOIN revenue_commission_instalments i ON i.id=a.commission_instalment_id
                WHERE l.id IN ({marks})""", tuple(line_ids),
        ).fetchall()
        status, prior = ("paid","claimed") if paid else ("claimed","paid")
        self.db.executemany("UPDATE revenue_commission_instalments SET status=? WHERE id=? AND status=?",
                            [(status,row["id"],prior) for row in rows])
        for commission in {row["commission_line_id"] for row in rows}:
            if paid and self.db.execute(
                "SELECT 1 FROM revenue_commission_instalments WHERE commission_line_id=? AND status<>'paid'",(commission,),
            ).fetchone():
                continue
            self.db.execute("UPDATE revenue_commission_lines SET status=? WHERE id=? AND status=?",
                            (status,commission,prior))

    def _ledger(self, event, uid, amount, debit, credit):
        self.service.append_balanced_ledger_event(event,"school_commission_bank",uid,amount,
            debit,credit,self.actor,None)

    def _apply(self, payment_id, lines, allocations, paid):
        for uid,cents in allocations.items():
            line = lines[uid]
            allocation_uid = new_uid("school-bank-allocation")
            self.db.execute(
                """INSERT INTO revenue_payment_allocations(uid,payment_id,invoice_line_id,statement_item_uid,
                   allocated_cents,confirmed_by,confirmed_at) VALUES(?,?,?,?,?,?,?)""",
                (allocation_uid,payment_id,line["id"],uid if line["target_kind"]=="vic" else None,
                 cents,self.actor,self.repo.now()),
            )
            debit,credit = (RECEIVABLE,UNAPPLIED) if paid else (UNAPPLIED,RECEIVABLE)
            self._ledger("reversal" if paid else "received",allocation_uid,cents,debit,credit)

    def allocate(self, receipt_uid, allocations, key):
        if not allocations:
            raise ValueError("请填写至少一项分配金额。")
        payload = {"scope":self.scope,"receipt_uid":receipt_uid,"allocations":allocations,"simulation":self.simulation}
        def operation():
            receipt = self._receipt(receipt_uid)
            lines = self._check_allocations(allocations,receipt["day"])
            total = sum(allocations.values())
            if total>receipt["unapplied"]:
                raise ValueError("超过这笔到账的待分配余额。")
            self._apply(receipt["id"],lines,allocations,False)
            self.db.execute("UPDATE revenue_payments SET allocated_cents=allocated_cents+? WHERE id=?",
                            (total,receipt["id"]))
            return {**payload,"uid":new_uid("school-bank-distribution"),"actor":self.actor}
        with self.repo.fee_write_transaction():
            return self.repo.command(idempotency_key="school-bank-allocate:"+_text(key,"提交编号",200),
                command_type=ALLOCATE,aggregate_type="school_commission_bank",payload=payload,
                actor_user_id=self.actor,operation=operation)

    def _settled_payments(self):
        if self.kind=="invoice":
            from revenue.toorak_settlement import _allocated_payments
            return _allocated_payments(self.db,[line["id"] for line in self.selected_lines()])
        return vic_payment_rows(self.db,self.target_uid)

    def summary(self):
        lines = self.selected_lines()
        total = sum(row["gross_cents"] for row in lines)
        assigned = sum(row["received"] for row in lines)
        if self.kind=="vic":
            record = self._vic()
            confirmed = json.loads(record["confirmed_json"]) if record["confirmed_json"] else None
            total = confirmed["gross_cents"] if confirmed else None
        payments = self._settled_payments()
        revision = (invoice_settlement_revision(self.db,self.target_uid,payments)
                    if self.kind=="invoice" else settlement_revision(payments))
        current = any(row["target_uid"]==self.target_uid and row["revision"]==revision
                      for row in self._events(RECONCILE))
        matched = bool(lines) and all(line["balance"]==0 for line in lines) and bool(payments)
        if self.kind=="invoice" and matched and not current:
            from revenue.toorak_settlement import settlement_summary

            current = settlement_summary(self.db,self.target_uid,[line["id"] for line in lines],
                                         total,formal=True)["status"]=="reconciled"
        status = "已核销" if matched and current else "已付清 · 待核销" if matched else "部分到账" if assigned else "未到账"
        if not assigned and payments:
            status = "已退回 · 待核对"
        excess = sum(max(0,-line["balance"]) for line in lines)
        if excess:
            status = "多收待处理"
        return {"total":total,"assigned":assigned,"status":status,"matched":matched,"excess":excess,
                "revision":revision,"payments":payments,"lines":lines}

    def reconcile(self, revision, note, key):
        _text(key,"提交编号",200)
        note = _text(note,"核销说明",600)
        def operation():
            summary = self.summary()
            if not summary["matched"] or revision!=summary["revision"]:
                raise ValueError("请核对完整分配及最新到账后再核销。")
            if self.kind=="invoice":
                self._claim_payment_state([line["id"] for line in summary["lines"]],True)
            uid = new_uid("school-bank-reconciliation")
            return {**payload,"uid":uid,"invoice_uid":self.target_uid,"confirmed_at":self.repo.now(),
                    "actor":self.actor,"confirmed_by":self.actor,"note":note,
                    "payment_uids":sorted({row["uid"] for row in summary["payments"]})}
        payload = {"scope":self.scope,"target_uid":self.target_uid,"target_kind":self.kind,
                   "revision":revision,"simulation":self.simulation}
        with self.repo.fee_write_transaction():
            return self.repo.command(idempotency_key="school-bank-reconcile:"+_key(payload),
                command_type=RECONCILE,aggregate_type="reconciliation",payload={**payload,"note":note},
                actor_user_id=self.actor,operation=operation)

    def differences(self):
        return [row for row in self._events(DIFFERENCE) if row["target_uid"]==self.target_uid]

    def review_difference(self, outcome, note, key):
        if outcome not in {"short","excess","correction"}:
            raise ValueError("请选择少付、多付或凭证更正。")
        note = _text(note,"差额核对说明",600)
        def operation():
            summary = self.summary()
            return {**payload,"uid":new_uid("school-bank-difference"),"actor":self.actor,
                    "recorded_at":self.repo.now(),"amount_due":summary["total"],
                    "allocated":summary["assigned"],"revision":summary["revision"]}
        payload = {"scope":self.scope,"target_uid":self.target_uid,"simulation":self.simulation,
                   "outcome":outcome,"note":note}
        with self.repo.fee_write_transaction():
            return self.repo.command(idempotency_key="school-bank-difference:"+_text(key,"提交编号",200),
                command_type=DIFFERENCE,aggregate_type="reconciliation",payload=payload,
                actor_user_id=self.actor,operation=operation)

    def evidence(self, uid):
        records = self.receipts()
        matches = [r["document_uid"] for r in records]
        matches.extend(item["document_uid"] for r in records for item in r["returns"])
        if uid not in matches:
            raise LookupError("找不到该银行交易凭证。")
        return self.repo.require_by_uid("revenue_documents",uid)
