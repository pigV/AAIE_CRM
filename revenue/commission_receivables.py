"""Common school commission periods, reservations and receivable presentation."""

from dataclasses import dataclass
from html import escape
from urllib.parse import quote
import json
import re


DUPLICATE = "该期已有草稿、申领或发票，请核对原记录。"
TRANSFER = "本轮为转学，新增学校佣金为零。"


@dataclass(frozen=True)
class Period:
    student: str
    school: int | None
    component: str
    course: str
    year: int | None
    phase: int | None

    def overlaps(self, other):
        if self.student != other.student:
            return False
        same_course = self.component == other.component or (
            (self.school is None or other.school is None or self.school == other.school)
            and (not self.course or not other.course or self.course == other.course)
        )
        return (same_course
                and (self.year is None or other.year is None or self.year == other.year)
                and (self.phase is None or other.phase is None or self.phase == other.phase))


def scope(row):
    period = row.get("academic_period") or ""
    annual = re.fullmatch(r"annual_(\d{4})(?:_instalment_(\d+))?", period)
    year = row.get("commission_year") or (int(annual[1]) if annual else None)
    phase = row.get("instalment_no") or (int(annual[2]) if annual and annual[2] else None)
    kind = row.get("course_kind")
    course = " ".join((row.get("course") or "").casefold().split())
    if kind == "language" or period == "whole_course" and kind != "main":
        course = "language:" + course if course else ""
    else:
        course = "main"
    return Period(str(row["student_id"]), row.get("school_id"), row["component_uid"], course, year, phase)


def draft_reservations(drafts, *, excluding=None):
    return [scope(line) for draft in drafts if draft["uid"] != excluding for line in draft["lines"]
            if not draft.get("withdrawal") and draft.get("target", ["school"])[0] in {"school", "authority"}]


def claim_reservations(db, student, simulation, *, include_history=True):
    rows = db.execute(
        """SELECT DISTINCT c.student_id, ec.uid AS component_uid,
                  coalesce(sc.school_id,a.school_id,en.school_id) AS school_id,
                  coalesce(sc.course_kind,'main') AS course_kind,sc.course_name AS course,
                  i.academic_period,
                  CASE WHEN i.academic_period IN ('year_1','first_year','first_half_year','whole_course')
                       THEN coalesce(json_extract(snap.canonical_json,'$.tuition_review.year'),
                            CAST(substr(json_extract(snap.canonical_json,
                                 '$.commencement.actual_commencement_date'),1,4) AS INTEGER)) END AS commission_year
             FROM revenue_claim_allocations ca JOIN revenue_claims q ON q.id=ca.claim_id
             JOIN revenue_commission_instalments i ON i.id=ca.commission_instalment_id
             JOIN revenue_commission_lines l ON l.id=i.commission_line_id
             JOIN revenue_enrolment_components ec ON ec.id=l.enrolment_component_id
             JOIN revenue_commercial_cases c ON c.id=ec.commercial_case_id
             LEFT JOIN cycle_final_acceptances a ON a.id=ec.final_acceptance_id
             LEFT JOIN student_school_enrolments en ON en.id=ec.school_enrolment_id
             LEFT JOIN revenue_school_courses sc ON sc.enrolment_component_id=ec.id AND sc.status='active'
             JOIN revenue_rule_snapshots snap ON snap.id=l.rule_snapshot_id
            WHERE c.student_id=? AND ec.component_kind='school'
              AND (q.status IN ('draft','issued') OR EXISTS(
                   SELECT 1 FROM revenue_invoice_lines il JOIN revenue_invoices invoice ON invoice.id=il.invoice_id
                    WHERE il.source_kind='claim' AND il.source_uid=q.uid AND invoice.status='issued'
                      AND invoice.document_kind='direct_commission_invoice'))
              AND coalesce(json_extract(snap.canonical_json,'$.school_commission_simulation'),
                           json_extract(snap.canonical_json,'$.pilot_simulation'),0)=?""",
        (student, int(simulation)),
    )
    reservations = [scope(dict(row)) for row in rows]
    if include_history:
        from revenue.school_commission_history import confirmed_reservations

        reservations.extend(confirmed_reservations(db,student,simulation))
    return reservations


def conflicts(row, reservations):
    current = scope(row)
    return any(current.overlaps(prior) for prior in reservations)


def unique_selection(rows):
    scopes = []
    for row in rows:
        if conflicts(row, scopes):
            raise ValueError(DUPLICATE)
        scopes.append(scope(row))


def legacy_forecast_row(forecast, school_id):
    return {"student_id": forecast["student_id"], "school_id": school_id,
            "component_uid": forecast["component_uid"], "course_kind": "main",
            "commission_year": int((forecast.get("commission_start")
                                    or forecast["commencement"]["actual_commencement_date"])[:4]),
            "academic_period": forecast["tuition"].get("academic_period", "year_1")}


def legacy_reservations(db, student, simulation, *, include_history=True):
    from revenue.institution_commission_draft import DRAFT, DRAFT_GST_CHANGED, DRAFT_REPREVIEWED

    drafts = [json.loads(item[0]) for item in db.execute(
        """SELECT coalesce((SELECT change.after_json FROM revenue_audit_events change
                            WHERE change.aggregate_uid=a.aggregate_uid AND change.action IN (?,?)
                            ORDER BY change.id DESC LIMIT 1),a.after_json)
             FROM revenue_audit_events a WHERE a.action=?
              AND json_extract(a.after_json,'$.simulation')=?
              AND EXISTS(SELECT 1 FROM json_each(a.after_json,'$.lines') AS line
                          WHERE json_extract(line.value,'$.student_id')=?)""",
        (DRAFT_GST_CHANGED, DRAFT_REPREVIEWED, DRAFT, int(simulation), student),
    )]
    from revenue.commission_invoice_review import withdrawal

    return draft_reservations([draft for draft in drafts if not withdrawal(db, draft)]) + claim_reservations(
        db, student, simulation, include_history=include_history,
    )


def change_review(workflow, terms, line, gross):
    from revenue.commission_tuition import confirmed_basis
    from revenue.act_invoice import TARGET as ACT
    from revenue.k12_annual import annual_amount, instalment_amount

    component_uid = line.get("component_uid")
    deferred_start = workflow._deferral_start(component_uid) if component_uid and hasattr(workflow, "_deferral_start") else None
    if deferred_start and deferred_start != line.get("commission_start"):
        return {"reason": "CoE 已延期，请保留原财务记录并人工核对计佣期间及差额。"}
    old = line.get("tuition_review")
    if not old:
        return {}
    if old["contract_revision"] != terms["revision"]:
        return {"reason":"合同已更正，请单独核对差额。"}
    current = confirmed_basis(workflow.db,old["component"],old["year"],old["period"],
                              old["contract_uid"],old["contract_revision"],workflow.pilot.simulation,grade=old["grade"])
    if not current:
        return {"reason":"原计佣依据已变更或待重新核对，请单独核对差额。"}
    if current["cents"] == old["cents"]:
        return {}
    if workflow.target == ACT or line.get("commission_band",{}).get("kind") == "fixed":
        return {"reason":"计佣学费已更正，请按原合同和结算凭证核对差额。"}
    if line.get("instalment_no"):
        amounts = instalment_amount(current["cents"],line["instalment_prior_portion"],
                                    line["instalment_portion"],line["rate_basis_points"],terms["gst"])
    else:
        amounts = annual_amount(current["cents"],10000,line["rate_basis_points"],terms["gst"])
    delta = amounts["gross_cents"] - gross
    return {"reason":f"计佣学费已更正，待审核差额 AUD {delta / 100:+,.2f}。","review_delta_cents":delta}


def history_lines(workflow, terms, history):
    """Read original invoice lines and allocations, without revaluing history."""
    from revenue.act_invoice import TARGET as ACT, stage_for

    for draft in history:
        if draft.get("withdrawal"):
            continue
        if invoice := draft.get("issued_invoice_uid"):
            records = workflow.db.execute(
                """SELECT il.source_uid, il.gross_cents, coalesce(sum(CASE
                            WHEN p.status='confirmed' AND p.counterparty_kind='institution'
                            THEN CASE p.payment_direction WHEN 'paid' THEN -a.allocated_cents
                                 ELSE a.allocated_cents END ELSE 0 END),0)
                     FROM revenue_invoices i JOIN revenue_invoice_lines il ON il.invoice_id=i.id
                     LEFT JOIN revenue_payment_allocations a ON a.invoice_line_id=il.id
                     LEFT JOIN revenue_payments p ON p.id=a.payment_id
                    WHERE i.uid=? AND i.status='issued' AND il.source_kind IN
                          ('institution_draft_line','authority_draft_line') GROUP BY il.id""",
                (invoice,),
            )
            amounts = {uid:(gross,received) for uid,gross,received in records}
            for line in draft["lines"]:
                if line["uid"] in amounts:
                    gross,received = amounts[line["uid"]]
                    status = "已收齐" if received >= gross else "部分到账" if received else "已开票"
                    yield {**line, "receivable_status":status, "receivable_cents":gross,
                           "outstanding_cents":max(0,gross-received),
                           **change_review(workflow,terms,line,gross)}
            continue
        act = stage_for(workflow.db, draft) if workflow.target == ACT else {}
        status = ("待签发最终发票" if act.get("confirmation") else "初始核价，待教育局确认"
                  if act.get("initial") else "已生成草稿")
        for line in draft["lines"]:
            yield {**line, "receivable_status":status, "projected_cents":line["gross_cents"],
                   "draft_uid":draft["uid"]}


def receivable_lines(workflow, terms, candidates, history):
    saved = list(history_lines(workflow, terms, history))
    by_period = {scope(row) for row in saved}
    from revenue.act_invoice import TARGET as ACT
    for row in candidates:
        if scope(row) in by_period:
            continue
        if row.get("uid"):
            if workflow.target == ACT:
                yield {**row, "receivable_status":"可提交初始核价", "projected_cents":row["gross_cents"]}
            else:
                yield {**row, "receivable_status":"可申领", "receivable_cents":row["gross_cents"],
                       "outstanding_cents":row["gross_cents"]}
        else:
            reason = row.get("reason") or ""
            status = "待凭证或核对" if row.get("needs_evidence") or "凭证" in reason else "待核对"
            yield {**row, "receivable_status":row.get("receivable_status",status)}
    yield from saved


def render_receivables(workflow, terms, candidates, history):
    def money(value):
        return "—" if value is None else f"AUD {value / 100:,.2f}"

    lines = []
    for row in receivable_lines(workflow, terms, candidates, history):
        period = row.get("commission_year") or row.get("academic_period") or "待核对"
        phase = f' · 第 {row["instalment_no"]} 期' if row.get("instalment_no") else ""
        name = row.get("student_name") or row["student_id"]
        detail = row.get("reason") or ""
        values = (name, row.get("school_name",""), row.get("course",""), f"{period}{phase}",
                  row.get("claimable_on") or "—", row["receivable_status"], detail,
                  money(row.get("projected_cents")), money(row.get("receivable_cents")),
                  money(row.get("outstanding_cents")))
        action = ""
        if row.get("draft_uid"):
            from revenue.institution_commission_draft_views import ROOT

            url = f'{ROOT}/{quote(workflow.uid, safe="")}?invoice={quote(row["draft_uid"], safe="")}'
            action = f'<a href="{escape(url, quote=True)}">查看原草稿</a>'
        elif row.get("uid") and row["receivable_status"] in {"可申领", "可提交初始核价"}:
            action = '<a href="#commission-invoice-selection">选择开票</a>'
        elif row.get("reason") == DUPLICATE:
            from revenue.school_commission_history import ROOT

            action = f'<a href="{ROOT}">核对历史申领</a>'
        lines.append("<tr>"+"".join(f"<td>{escape(str(value))}</td>" for value in values)
                     +f"<td>{action}</td></tr>")
    if not lines:
        return "<h3>佣金应收明细</h3><p>暂无可核对的入学项目或期次。</p>"
    heads = ("学生","学校","课程","年度／期次","最早可申领日","状态","核对事项","预计","正式应收","未收余额","开票")
    return (f'<h3>佣金应收明细</h3><p>付款主体 {escape(terms["payer"])}</p>'
            '<div class="table-wrap"><table><thead><tr>'
            +"".join(f"<th>{head}</th>" for head in heads)+"</tr></thead><tbody>"
            +"".join(lines)+"</tbody></table></div>")
