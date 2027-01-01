"""Evidence-backed Master Agent receivables, separate from school invoicing."""

from datetime import date
from hashlib import sha256
import json
import re
import unicodedata

from revenue.master_agent_contracts import BASES, iso_date, preview_claim
from revenue.money import aud_cents
from revenue.repository import canonical_json, new_uid
from revenue.school_commencement import can_confirm_coe

AGGREGATE = "master_agent_receivable"
EVIDENCE = "master_agent_commission_evidence_confirmed"
POSTED = "master_agent_receivable_recorded"
DOCUMENT_TYPES = {
    "tuition_paid": {"tuitionreceipt", "paymentreceipt"},
    "tuition_payable": {"offer", "signedoffer", "coe", "tuitioninvoice"},
    "other": {"others", "offer", "signedoffer", "coe", "tuitionreceipt", "tuitioninvoice"},
}
INVALID_OFFERS = {"void", "voided", "cancelled", "canceled", "expired", "rejected",
                  "superseded", "withdrawn", "invalid_record"}


def _key(value):
    return " ".join(unicodedata.normalize("NFKC", str(value or "")).casefold().split())


def _digest(value):
    return sha256(canonical_json(value).encode()).hexdigest()


def _number(form, field, minimum, maximum, label):
    value = str(form.get(field) or "")
    if not value.isascii() or not value.isdecimal() or len(value) > 12 or not minimum <= int(value) <= maximum:
        raise ValueError(f"请填写有效的{label}。")
    return int(value)


def _events(db, action, *, offer_id=None, agent_uid=None, student_id=None):
    rows = db.execute(
        """SELECT after_json FROM revenue_audit_events
            WHERE aggregate_type=? AND action=?
              AND (? IS NULL OR CAST(json_extract(after_json,'$.offer_id') AS TEXT)=?)
              AND (? IS NULL OR json_extract(after_json,'$.agent_uid')=?)
              AND (? IS NULL OR json_extract(after_json,'$.student_id')=?)
            ORDER BY id DESC""",
        (AGGREGATE, action, offer_id, offer_id, agent_uid, agent_uid, student_id, student_id),
    )
    return [json.loads(row[0]) for row in rows]


def _evidence(db, *, offer_id=None, agent_uid=None):
    latest = {}
    for item in _events(db, EVIDENCE, offer_id=offer_id, agent_uid=agent_uid):
        latest.setdefault((item["offer_id"], item["year"], item["phase"]), item)
    return latest.values()


def _offer_route(db, offer_id):
    from revenue.offer_agent_routing import records_for_student

    offer = db.execute("""SELECT o.student_id,o.school_name,o.school_id,o.application_cycle_id,o.offer_status,
                                  c.student_id AS cycle_student,s.deleted_at
                             FROM offers o JOIN students s ON s.student_id=o.student_id
                        LEFT JOIN application_cycles c ON c.id=o.application_cycle_id
                            WHERE o.id=?""", (offer_id,)).fetchone()
    if offer is None:
        return None, None
    return offer, records_for_student(db, offer["student_id"]).get(offer_id)


def _proof(db, item):
    if item["basis"] == "agent_received":
        row = db.execute(
            """SELECT i.id,i.program_text FROM revenue_master_agent_statement_items i
                 JOIN revenue_master_agent_statements s ON s.id=i.statement_id
                 JOIN revenue_entities e ON e.id=s.master_agent_entity_id
                WHERE i.id=? AND e.uid=? AND trim(i.student_reference)=?
                  AND s.status IN ('reviewed','reconciled') AND s.currency_code='AUD'
                  AND i.gross_commission_cents=? AND s.period_start<=? AND s.period_end>=?""",
            (item["proof_id"], item["agent_uid"], item["student_id"], item["basis_cents"],
             item["proof_date"], item["proof_date"]),
        ).fetchone()
        return row if row and _key(row["program_text"]) == _key(item["course"]) else None
    row = db.execute(
        """SELECT id,document_type FROM student_documents WHERE id=? AND student_id=?
            AND is_active=1 AND coalesce(document_status,'active')='active' AND coalesce(voided_at,'')=''""",
        (item["proof_id"], item["student_id"]),
    ).fetchone()
    return row if row and _key(row["document_type"]) in DOCUMENT_TYPES[item["basis"]] else None


def receivable_scope(student, institution, course, year, phase):
    return student, _key(institution), _key(course), int(year), int(phase)


def _scope(item, route):
    return list(receivable_scope(item["student_id"], route["institution"], route["course"],
                                 item["year"], item["phase"]))


def recorded_receivables(db):
    """Read immutable postings in their original order, with the payer's current display name."""
    for raw, payer in db.execute(
        """SELECT a.after_json, e.legal_name FROM revenue_audit_events a
             JOIN revenue_entities e ON e.uid=json_extract(a.after_json,'$.agent_uid')
            WHERE a.aggregate_type=? AND a.action=? AND e.entity_type='master_agent'
            ORDER BY a.id""",
        (AGGREGATE, POSTED),
    ):
        yield json.loads(raw), payer


def _same_course(institution, course, route):
    return (not institution or _key(institution) == _key(route["institution"])) and (
        not course or _key(course) == _key(route["course"])
    )


def _old_record(db, item, offer, route, simulation):
    from revenue.commission_receivables import Period, legacy_reservations
    from revenue.kokos_intake import ENTITY, MATCH, STATEMENT
    from revenue.school_commission_history import latest_reviews

    student, year, phase = item["student_id"], item["year"], item["phase"]
    for row in latest_reviews(db, simulation, student=student):
        same_school = offer["school_id"] and row.get("school_id") == offer["school_id"]
        if row["state"] in {"claimed", "paid"} and row["commission_year"] == year and (
            row.get("instalment_no") in (None, phase)
        ) and (same_school or _same_course(row.get("school"), row.get("course"), route)):
            return "同一期已有历史申领或到账记录。"
    if offer["school_id"]:
        period = Period(student, offer["school_id"], f"agent-offer:{item['offer_id']}",
                        "main", year, phase)
        if any(period.overlaps(row) for row in legacy_reservations(db, student, simulation, include_history=False)):
            return "同一期已有学校佣金申领或发票，请核对原记录。"

    start, end = f"{year:04d}-01-01", f"{year:04d}-12-31"
    statements = db.execute(
        """SELECT DISTINCT i.id,i.program_text,
                 CASE WHEN json_valid(i.raw_evidence_json) THEN i.raw_evidence_json END AS raw_evidence_json,
                 s.status,
                 exists(SELECT 1 FROM revenue_statement_matches m
                         WHERE m.statement_item_id=i.id AND m.match_status='confirmed') AS matched,
                 exists(SELECT 1 FROM revenue_invoice_lines l JOIN revenue_invoices v ON v.id=l.invoice_id
                         WHERE l.source_kind='master_agent_statement_item' AND l.source_uid=i.uid
                           AND v.status='issued') AS invoiced
            FROM revenue_master_agent_statement_items i JOIN revenue_master_agent_statements s ON s.id=i.statement_id
            LEFT JOIN revenue_statement_matches sm ON sm.statement_item_id=i.id AND sm.match_status='confirmed'
            LEFT JOIN revenue_commission_lines cl ON cl.id=sm.commission_line_id
            LEFT JOIN revenue_commercial_cases c ON c.id=cl.commercial_case_id
           WHERE s.status<>'superseded' AND (trim(i.student_reference)=? OR c.student_id=?)
             AND (s.period_end IS NULL OR s.period_end>=?)
             AND (s.period_start IS NULL OR s.period_start<=?)""", (student, student, start, end),
    )
    for row in statements:
        raw = json.loads(row["raw_evidence_json"] or "{}")
        if not isinstance(raw, dict):
            raw = {}
        prior_phase = raw.get("instalment_no")
        if prior_phase and str(prior_phase).isdigit() and int(prior_phase) != phase:
            continue
        if not _same_course(raw.get("provider") or raw.get("provider_text"), row["program_text"], route):
            continue
        source = item["basis"] == "agent_received" and item["proof_id"] == row["id"]
        if not source or row["matched"] or row["invoiced"] or row["status"] == "reconciled":
            return "同一期已有代理结算、匹配或发票记录，请核对原记录。"

    if item["agent_uid"] == ENTITY:
        previews = {p["uid"]:p for (raw,) in db.execute(
            "SELECT after_json FROM revenue_audit_events WHERE action=?", (STATEMENT,)
        ) if (p:=json.loads(raw))["period_start"] <= end and p["period_end"] >= start}
        seen = set()
        for (raw,) in db.execute("SELECT after_json FROM revenue_audit_events WHERE action=? ORDER BY id DESC", (MATCH,)):
            review = json.loads(raw)
            key = review["preview_uid"], review["line"]
            if key in seen:
                continue
            seen.add(key)
            target = review.get("target")
            if key[0] in previews and target and str(target.get("student_id")) == student and _same_course(
                target.get("institution"), target.get("course"), route
            ):
                return "已有 KOKOS 结算匹配，请核对是否为同一期。"

    for row in db.execute(
        """SELECT coalesce(sp.provider_name,p.provider_name) AS provider,
                 coalesce(seg.course_name,a.course_name) AS course, a.intake
            FROM higher_education_commission_lines l JOIN higher_education_applications a ON a.id=l.application_id
            JOIN application_cycles c ON c.id=a.application_cycle_id
            LEFT JOIN higher_education_package_segments seg ON seg.id=l.package_segment_id
            LEFT JOIN higher_education_providers sp ON sp.id=seg.teaching_provider_id
            LEFT JOIN higher_education_providers p ON p.id=a.provider_id
           WHERE c.student_id=? AND lower(l.status) NOT IN ('withdrawn','cancelled','void')""", (student,),
    ):
        years = {int(value) for value in re.findall(r"\b(?:19|20)\d{2}\b", row["intake"] or "")}
        if (not years or year in years) and _same_course(row["provider"], row["course"], route):
            return "该课程已有高教佣金记录，待核对期次以避免重复入账。"
    return ""


def _evaluate(db, item, simulation):
    from revenue.offer_agent_routing import offer_claim_basis

    offer, route = _offer_route(db, item["offer_id"])
    if not offer or not route or offer["deleted_at"] or not route["verified"] or (
        route["channel"] != item["agent_uid"] or offer["student_id"] != item["student_id"]
        or offer["cycle_student"] != item["student_id"] or offer["application_cycle_id"] != route["cycle_id"]
        or offer["school_name"] != route["institution"] or _key(offer["offer_status"]) in INVALID_OFFERS
    ):
        return None, "待核对有效 Offer、实际递交渠道或申请轮次。"
    if (item["cycle_id"], item["institution"], item["course"]) != (
        route["cycle_id"], route["institution"], route["course"]
    ):
        return None, "课程或申请范围已有变更，请重新核对计佣凭证。"
    rule = offer_claim_basis(db, item["offer_id"], item["student_id"], item["claim_on"], agent_uid=item["agent_uid"])
    if not rule:
        return None, "合同适用日无唯一有效的签署合同，或合同未覆盖本课程或办公室。"
    if item["basis"] != rule["basis"] or not _proof(db, item):
        return None, "待补有效的合同计佣凭证，或核对金额基数。"

    scope = _scope(item, route)
    for posted in _events(db, POSTED, student_id=item["student_id"]):
        same_offer_period = (posted["offer_id"], posted["year"], posted["phase"]) == (
            item["offer_id"], item["year"], item["phase"]
        )
        if posted["scope"] == scope or same_offer_period:
            return None, "" if posted["offer_id"] == item["offer_id"] and posted["evidence_uid"] == item["uid"] and (
                rule["uid"] == posted["contract_uid"]
            ) else "本期已有应收。新凭证或合同差额待核对，原应收保留。"
        if (posted["scope"][:3] == scope[:3] and posted["agent_uid"] == item["agent_uid"]
                and (posted["basis"], posted["proof_id"]) == (item["basis"], item["proof_id"])):
            return None, "同一计佣凭证已用于其他记录，请核对款项分配。"
    if reason := _old_record(db, item, offer, route, simulation):
        return None, reason
    cents = preview_claim(rule, item["basis"], item["basis_cents"])
    if cents <= 0:
        return None, "按合同计算后的金额不足一分，待核对。"
    return {**item, "evidence_uid": item["uid"], "scope": scope, "contract_uid":rule["uid"],
            "contract_version":rule["version"], "rate_basis_points":rule["rate_basis_points"],
            "receivable_cents":cents, "currency":"AUD"}, ""


class MasterAgentReceivables:
    def __init__(self, repo, actor, *, simulation=False):
        self.repo, self.db, self.actor = repo, repo.connection, actor
        self.simulation = simulation

    def _post(self, item):
        row, reason = _evaluate(self.db, item, self.simulation)
        if row is None:
            return {"reason":reason}
        return self.repo.command(
            idempotency_key=f"{POSTED}:{_digest(row['scope'])}", command_type=POSTED,
            aggregate_type=AGGREGATE, payload={"scope":row["scope"]}, actor_user_id=self.actor,
            operation=lambda: {**row,"uid":new_uid("agent-receivable"),"recorded_at":self.repo.now()},
        )

    def _record_evidence(self, item, token):
        return self.repo.command(
            idempotency_key=f"{EVIDENCE}:{token}",
            command_type=EVIDENCE, aggregate_type=AGGREGATE, payload=item, actor_user_id=self.actor,
            operation=lambda: {**item,"uid":new_uid("agent-evidence"),"confirmed_at":self.repo.now()},
        )

    def confirm_evidence(self, agent_uid, form):
        token = str(form.get("idempotency_key") or "").strip()
        if not token or len(token) > 160:
            raise ValueError("缺少提交编号，请刷新后重试。")
        amount = aud_cents(form.get("basis_amount"))
        basis = form.get("basis")
        if basis not in BASES or amount <= 0 or form.get("reviewed") != "1":
            raise ValueError("请核对合同认可的金额、凭证及申领条件后确认。")
        claim_on = iso_date(form.get("claim_on"), "合同适用日期")
        proof_date = iso_date(form.get("proof_date"), "凭证日期")
        today = date.today().isoformat()
        if claim_on > today or proof_date > today:
            raise ValueError("合同适用日期和凭证日期不能晚于今天。")
        offer_id = _number(form,"offer_id",1,999999999999,"Offer 编号")
        with self.repo.fee_write_transaction():
            if not can_confirm_coe(self.db, self.actor):
                raise PermissionError("仅 sonnyz 可核对 Master Agent 计佣凭证。")
            offer, route = _offer_route(self.db, offer_id)
            if not offer or offer["deleted_at"] or not route or route["channel"] != agent_uid or not route["course"]:
                raise ValueError("请先在该 Offer 保存此代理及对应课程段。")
            item = {"offer_id":offer_id, "agent_uid":agent_uid, "student_id":offer["student_id"],
                    "cycle_id":route["cycle_id"], "institution":route["institution"], "course":route["course"],
                    "claim_on":claim_on, "proof_date":proof_date, "basis":basis, "basis_cents":amount,
                    "proof_id":_number(form,"proof_id",1,999999999999,"凭证编号"),
                    "year":_number(form,"year",1900,9998,"计佣年度"),
                    "phase":_number(form,"phase",1,99,"计佣期次")}
            if not _proof(self.db, item):
                raise ValueError("找不到和该学生及基数相符的有效计佣凭证。")
            prior = next((row for row in _evidence(self.db, offer_id=str(offer_id))
                          if (row["year"],row["phase"]) == (item["year"],item["phase"])), None)
            if prior and all(prior[key] == value for key,value in item.items()):
                return self._post(prior)
            saved = self._record_evidence(item, token)
            current = next(row for row in _evidence(self.db, offer_id=str(offer_id))
                           if (row["year"],row["phase"]) == (item["year"],item["phase"]))
            return self._post(current if saved["uid"] != current["uid"] else saved)

    def recheck(self, *, offer_id=None, agent_uid=None):
        criteria = {"offer_id":str(offer_id) if offer_id else None,"agent_uid":agent_uid}
        if not _evidence(self.db, **criteria):
            return
        with self.repo.fee_write_transaction():
            for evidence in _evidence(self.db, **criteria):
                self._post(evidence)

    def data(self, agent_uid):
        rows = list(_evidence(self.db, agent_uid=agent_uid))
        existing = _events(self.db, POSTED, agent_uid=agent_uid)
        pending = []
        for item in rows:
            row, reason = _evaluate(self.db, item, self.simulation)
            if reason or row:
                pending.append({**item,"reason":reason or "待重新核对并确认凭证。"})
        return {"receivables":existing,"pending":pending}
