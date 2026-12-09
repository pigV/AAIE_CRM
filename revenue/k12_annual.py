"""Confirmed annual school facts and automatic commission assessment."""
from datetime import date, datetime, timedelta
import json
import re
from zoneinfo import ZoneInfo

from revenue.k12_tuition import resolve_annual_tuition
from revenue.money import apply_basis_points, aud_cents, commission_gst_amounts

REVIEW = "k12_commission_year_reviewed"
MODES = {"first_year", "first_half_year", "each_year"}
HISTORY = {"unclaimed", "claimed", "paid"}


def today_local():
    return datetime.now(ZoneInfo("Australia/Melbourne")).date()


def supports(workflow, terms):
    """Keep the separate RCTI, NSW IEC, HE and language workflows."""
    return (workflow.target[0] in {"school", "authority"}
            and terms["period"] in MODES and not terms.get("payment_mode"))


def term_covers(terms, first_day, annual_day, year):
    if annual_day.year != year or annual_day < first_day:
        return False
    if terms["period"] != "each_year" and first_day.year != year:
        return False
    return terms["start"] <= annual_day.isoformat() <= terms["end"]


def wait_until(terms, first_day, annual_day):
    days = terms.get("commencement_days")
    if days is None:
        match = re.search(r"\bcommenced at least (\d{1,3}) days? ago\b", terms.get("conditions", ""), re.I)
        if not match:
            return None
        days = int(match[1])
    anchor = first_day if first_day.year == annual_day.year else annual_day
    return anchor + timedelta(days=days)


def annual_amount(cents, portion, rate, gst):
    tuition = apply_basis_points(cents, portion)
    return {"tuition_cents": tuition, **commission_gst_amounts(apply_basis_points(tuition, rate), gst)}


def historic_gate(year, today, status):
    if status in {"claimed", "paid"}:
        return "该年度已申领或已收款。"
    if year < today.year and status != "unclaimed":
        return "请核对该年度是否已在系统外申领。"
    return ""


def has_enrolment_schema(connection):
    return {"school_id", "student_id", "start_date", "end_date", "status", "enrolment_role",
            "year_level_snapshot"} <= {r[1] for r in connection.execute("PRAGMA table_info(student_school_enrolments)")}


def enrolments(workflow, component):
    if not has_enrolment_schema(workflow.db):
        return []
    school_id = component.get("school_id") or workflow.target[1]
    return workflow.db.execute(
        """SELECT start_date,end_date,year_level_snapshot, id FROM student_school_enrolments
            WHERE school_id=? AND student_id=?
              AND ((enrolment_role='current' AND status='active') OR status='ended')
            ORDER BY start_date,id""", (school_id, component["student_id"]),
    ).fetchall()


def _covers_enrolment(rows, day, today):
    return [row for row in rows if row[0] and row[0] <= day <= (row[1] or today.isoformat())]


def _commencement(workflow, component):
    return workflow.db.execute(
        """SELECT uid,actual_commencement_date FROM revenue_commencement_facts
             WHERE enrolment_component_id=? AND status='confirmed'""",
        (component["component_id"],),
    ).fetchone()


def _other_matching_contract(workflow, day):
    from revenue.institution_commission_draft import CONFIRMED
    rows = workflow.db.execute(
        """SELECT a.aggregate_uid,a.after_json FROM revenue_audit_events a
            JOIN revenue_rule_snapshots s ON s.uid=a.aggregate_uid
           WHERE a.action=? AND a.aggregate_uid<>?
             AND json_extract(s.canonical_json,'$.pilot_simulation')=?
             AND json_extract(a.after_json,'$.target[0]')=?
             AND json_extract(a.after_json,'$.target[1]')=?
             AND NOT EXISTS (SELECT 1 FROM revenue_audit_events r
                             WHERE r.aggregate_uid=a.aggregate_uid AND r.action=? AND r.id>a.id)""",
        (CONFIRMED, workflow.uid, int(workflow.pilot.simulation), *workflow.target, CONFIRMED),
    )
    return any(terms["start"] <= day <= terms["end"] for _, raw in rows if (terms := json.loads(raw)))


def reviews(workflow, component):
    school = component.get("school_id") or workflow.target[1]
    return [json.loads(row[0]) for row in workflow.db.execute(
        """SELECT a.after_json FROM revenue_audit_events a WHERE a.action=?
             AND a.aggregate_uid=?
             AND a.id=(SELECT max(b.id) FROM revenue_audit_events b WHERE b.action=a.action
               AND b.aggregate_type=a.aggregate_type AND b.aggregate_uid=a.aggregate_uid
               AND json_extract(b.after_json,'$.year')=json_extract(a.after_json,'$.year'))
             ORDER BY json_extract(a.after_json,'$.year')""",
        (REVIEW, f'{int(workflow.pilot.simulation)}:{school}:{component["student_id"]}'),
    )]


def save_review(workflow, form, terms, key):
    if not supports(workflow, terms):
        raise PermissionError("此合同使用独立的申领及结算方式。")
    component = next((row for row in workflow._main_components(historical=True)
                      if row.get("component_uid") == form.get("component") and not row.get("assignment_reason")), None)
    if not component:
        raise ValueError("请选择与本合同关联的入学项目。")
    day = date.fromisoformat(str(form.get("annual_day") or ""))
    today = today_local()
    matches = _covers_enrolment(enrolments(workflow, component), day.isoformat(), today)
    first = _commencement(workflow, component)
    if day > today or len(matches) != 1 or not first:
        raise ValueError("请先核对该年度正式在读记录与实际开学日。")
    if not term_covers(terms, date.fromisoformat(first["actual_commencement_date"]), day, day.year):
        raise ValueError("该日期或年度不适用这份合同。")
    if _other_matching_contract(workflow, day.isoformat()) and form.get("contract_reviewed") != "1":
        raise ValueError("有多份合同适用该日，请核对后明确选择本合同。")
    raw_grade = str(form.get("grade") or "").strip()
    if not re.fullmatch(r"(?:Year (?:[1-9]|1[0-2])|Prep / Foundation)", raw_grade):
        raise ValueError("请选择已确认年级。")
    reference = str(form.get("reference") or "").strip()
    history = str(form.get("history") or "")
    tier = str(form.get("tier") or "")
    portion = aud_cents(str(form.get("portion") or ""))
    if (not reference or len(reference)>240 or form.get("eligible") != "1" or tier not in terms["rates"]
            or not 0 < portion <= 10000 or (history and history not in HISTORY)):
        raise ValueError("请填写凭证来源、佣金档位和按合同确认的计佣学费比例。")
    if terms["period"] == "first_half_year" and portion > 5000:
        raise ValueError("首半年计佣学费不能超过确认的全年学费的一半。")
    registration_reference = form.get("registration_reference", "")
    if terms.get("registration_required") and (
        not isinstance(registration_reference, str) or not 0 < len(registration_reference.strip()) <= 240
    ):
        raise ValueError("请填写已核对的学校注册凭证编号或来源。")
    school = component.get("school_id") or workflow.target[1]
    group = f'{int(workflow.pilot.simulation)}:{school}:{component["student_id"]}'
    value = {"uid":group,"year":day.year,"day":day.isoformat(),"grade":raw_grade,"portion":portion,
             "reference":reference,"history":history,"tier":tier,"school_id":school,
             "student_id":component["student_id"],"contract_uid":workflow.uid,
             "contract_revision":terms.get("evidence_revision",terms["revision"]),
             "enrolment_id":matches[0][3],"commencement_uid":first["uid"],
             "contract_reviewed":form.get("contract_reviewed") == "1"}
    if terms.get("registration_required"):
        value["registration_reference"] = registration_reference.strip()

    def operation():
        if any(line.get("school_id") == school and line["student_id"] == component["student_id"]
               and line.get("commission_year") == day.year and workflow.invoice_issued(draft["uid"])
               for draft in workflow._drafts_for_target() for line in draft["lines"]):
            raise ValueError("该年度已签发发票，请保留记录并复核差额。")
        return value

    return workflow.repo.command(idempotency_key=key, command_type=REVIEW,
        aggregate_type="k12_commission_year", payload=value, actor_user_id=workflow.actor, operation=operation)


def candidates_for_component(workflow, terms, student, base, drafts, *, excluding_draft=None):
    rows = enrolments(workflow, student)
    if not rows:
        return None
    base = {**base, "annual_review": True}
    school = student.get("school_id") or workflow.target[1]
    saved = reviews(workflow, student)
    today = today_local()
    first = _commencement(workflow, student)
    if not saved:
        return [{**base, "reason":"请核对该年度在读年级及申领凭证。"}]
    output = []
    for fact in saved:
        row = {**base, "school_id": school, "commission_year": fact["year"], "grade": fact["grade"]}
        period = f'annual_{fact["year"]}'
        matching = _covers_enrolment(rows, fact["day"], today)
        reason = historic_gate(fact["year"], today, fact["history"])
        if (not first or len(matching) != 1 or matching[0][3] != fact["enrolment_id"]
                or first["uid"] != fact["commencement_uid"]):
            reason = "在读或实际开学记录有变化，请重新核对。"
        elif (fact["contract_uid"] != workflow.uid or fact["contract_revision"] != terms.get("evidence_revision", terms["revision"])
              or not term_covers(terms, date.fromisoformat(first["actual_commencement_date"]),
                                 date.fromisoformat(fact["day"]), fact["year"])
              or (_other_matching_contract(workflow, fact["day"]) and not fact["contract_reviewed"])):
            reason = "该年度的适用合同待核对。"
        if not reason and any(
            (line.get("school_id") == school and line["student_id"] == student["student_id"]
             and line.get("commission_year") == fact["year"])
            or (line["component_uid"] == student["component_uid"]
                and (line["academic_period"] == period or not line.get("commission_year")))
            for draft in drafts if draft["uid"] != excluding_draft for line in draft["lines"]
        ):
            reason = "该年度已有申领草稿或发票，请核对历史单据。"
        if not reason and workflow.db.execute(
            """SELECT 1 FROM revenue_commission_lines l
                 JOIN revenue_commission_instalments i ON i.commission_line_id=l.id
                 JOIN revenue_claim_allocations a ON a.commission_instalment_id=i.id
                 WHERE l.enrolment_component_id=? LIMIT 1""", (student["component_id"],),
        ).fetchone():
            reason = "已有佣金申领记录，请核对历史单据。"
        if not reason and terms.get("registration_required") and not fact.get("registration_reference"):
            reason = "请补充并核对当年学校注册凭证。"
        if not reason:
            earliest = wait_until(terms, date.fromisoformat(first["actual_commencement_date"]),
                                  date.fromisoformat(fact["day"]))
            if earliest and earliest > today:
                reason = f"按合同最早可于 {earliest.isoformat()} 申领。"
        if reason:
            output.append({**row,"reason":reason})
            continue
        fee = resolve_annual_tuition(workflow.db, school, fact["year"], fact["grade"])
        if fee["status"] != "resolved":
            output.append({**row, "reason":"该年度年级学费待核对或补充。"})
            continue
        rate = terms["rates"][fact["tier"]]
        amounts = annual_amount(fee["cents"], fact["portion"], rate, terms["gst"])
        if not amounts["gross_cents"]:
            output.append({**row,"reason":"计算后佣金金额为零。"})
            continue
        from revenue.institution_commission_draft import _digest
        row.update(uid=f'{student["component_uid"]}:{period}',academic_period=period,rate_basis_points=rate,
                   evidence=fact["reference"],tuition_source=fee, **amounts)
        row["revision"] = _digest([terms["revision"], fact, row])
        output.append(row)
    return output


def line_description(line, fallback_school=""):
    if not line.get("commission_year"):
        return None
    cents = line["tuition_cents"]
    rate = line["rate_basis_points"]
    return " | ".join((line["student_name"], line["student_id"], line.get("school_name") or fallback_school,
                       str(line["commission_year"]), line["grade"],
                       f"Tuition AUD {cents // 100:,}.{cents % 100:02d}",
                       f"Commission {rate / 100:g}%"))
