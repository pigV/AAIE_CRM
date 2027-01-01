"""Confirmed annual school facts and automatic commission assessment."""
from calendar import monthrange
from datetime import date, datetime, timedelta
import json
import re
from zoneinfo import ZoneInfo

from revenue.k12_automatic import automatic_review
from revenue.k12_tuition import resolve_annual_tuition
from revenue.money import apply_basis_points, aud_cents, commission_gst_amounts

REVIEW = "k12_commission_year_reviewed"
MODES = {"first_year", "first_half_year", "each_year"}
HISTORY = {"unclaimed", "claimed", "paid"}
_SPLIT_CONDITION = re.compile(r"12个月分(?:2|两)次(?:给|支付)佣金[。.]?")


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


def split_instalments(workflow, terms):
    """Recognize the reviewed first-year clause without assuming either schedule."""
    condition = "".join(str(terms.get("conditions") or "").split())
    return (workflow.target[0] == "school" and terms.get("period") == "first_year"
            and not terms.get("payment_mode") and bool(_SPLIT_CONDITION.fullmatch(condition)))


def _within_first_twelve_months(first, day):
    end_day = min(first.day, monthrange(first.year + 1, first.month)[1])
    anniversary = date(first.year + 1, first.month, end_day)
    return first <= day < anniversary


def _split_term_covers(terms, first, day):
    return (_within_first_twelve_months(first, day)
            and terms["start"] <= first.isoformat() <= terms["end"]
            and terms["start"] <= day.isoformat() <= terms["end"])


def _period(year, instalment_no):
    return f"annual_{year}_instalment_{instalment_no}" if instalment_no else f"annual_{year}"


def _reserved(line, student, school, year, instalment_no):
    same_component = line["component_uid"] == student["component_uid"]
    same_year = (line.get("school_id") == school and line["student_id"] == student["student_id"]
                 and line.get("commission_year") == year)
    if instalment_no:
        prior_instalment = line.get("instalment_no")
        return ((same_year and prior_instalment in (None, instalment_no))
                or (same_component and not prior_instalment))
    return (same_year or (same_component
                        and (line["academic_period"] == _period(year, None) or not line.get("commission_year"))))


def _split_prior(fact, saved, terms):
    """Check dates and the total against the other reviewed instalment."""
    instalment_no = fact["instalment_no"]
    other = next((item for item in saved if item["year"] == fact["year"]
                  and item.get("instalment_no") == 3 - instalment_no
                  and item["contract_uid"] == fact["contract_uid"]
                  and item["contract_revision"] == terms.get("evidence_revision", terms["revision"])), None)
    if other is None:
        if instalment_no == 2:
            raise ValueError("请先核对第 1 期分期申领。")
        return 0
    first, second = (fact, other) if instalment_no == 1 else (other, fact)
    if first["claimable_on"] >= second["claimable_on"]:
        raise ValueError("第 2 期可申领日期须晚于第 1 期。")
    if first["commencement_uid"] != second["commencement_uid"]:
        raise ValueError("实际开学凭证已变化，请先核对两期。")
    if first["grade"] != second["grade"] or first["tier"] != second["tier"]:
        raise ValueError("两期须按同一份首年年级与佣金档位核对。")
    if first["portion"] + second["portion"] > 10000:
        raise ValueError("两期计佣学费比例合计不得超过 100%。")
    return first["portion"] if instalment_no == 2 else 0


def instalment_amount(cents, previous_portion, portion, rate, gst):
    """Allocate the rounded year-to-date total without paying a rounding cent twice."""
    total = annual_amount(cents, previous_portion + portion, rate, gst)
    already = annual_amount(cents, previous_portion, rate, gst)
    return {field: total[field] - already[field] for field in total}


def wait_until(terms, first_day, annual_day):
    days = terms.get("commencement_days")
    if days is None:
        conditions = " ".join(str(terms.get("conditions") or "").split())
        match = re.search(r"\bcommenced at least (\d{1,3}) days? ago\b", conditions, re.I)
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
               AND json_extract(b.after_json,'$.year')=json_extract(a.after_json,'$.year')
               AND coalesce(json_extract(b.after_json,'$.instalment_no'),0)
                   =coalesce(json_extract(a.after_json,'$.instalment_no'),0))
             ORDER BY json_extract(a.after_json,'$.year'),
                      coalesce(json_extract(a.after_json,'$.instalment_no'),0)""",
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
    actual_start = date.fromisoformat(first["actual_commencement_date"])
    deferred_start = workflow._deferral_start(component["component_uid"]) if hasattr(workflow, "_deferral_start") else None
    began = date.fromisoformat(deferred_start) if deferred_start else actual_start
    if deferred_start and (day < began or actual_start < began):
        raise ValueError("请按延期新版 CoE 重新核对入学及实际到校记录。")
    split = split_instalments(workflow, terms)
    instalment_no = None
    year = day.year
    contract_day = day
    if split:
        year = began.year
        contract_day = began
        raw_instalment = form.get("instalment_no")
        if raw_instalment not in ("1", "2") or not form.get("claimable_on"):
            raise ValueError("请选择分期期次并填写有凭证的可申领日期。")
        instalment_no = int(raw_instalment)
        claimable_on = date.fromisoformat(str(form["claimable_on"]))
        if not _within_first_twelve_months(began, claimable_on):
            raise ValueError("分期可申领日期须在实际开学后的首 12 个月内。")
    covered = _split_term_covers(terms, began, day) if split else term_covers(terms, began, day, year)
    if not covered:
        raise ValueError("该日期或年度不适用这份合同。")
    if _other_matching_contract(workflow, contract_day.isoformat()) and form.get("contract_reviewed") != "1":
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
    value = {"uid":group,"year":year,"day":day.isoformat(),"grade":raw_grade,"portion":portion,
             "reference":reference,"history":history,"tier":tier,"school_id":school,
             "student_id":component["student_id"],"contract_uid":workflow.uid,
             "contract_revision":terms.get("evidence_revision",terms["revision"]),
             "enrolment_id":matches[0][3],"commencement_uid":first["uid"],
             "contract_reviewed":form.get("contract_reviewed") == "1"}
    if terms.get("registration_required"):
        value["registration_reference"] = registration_reference.strip()
    if deferred_start:
        value["commission_start"] = deferred_start

    if split:
        value.update(instalment_no=instalment_no, claimable_on=claimable_on.isoformat())

    def operation():
        drafts = workflow._drafts_for_target()
        if split:
            if any(_reserved(line, component, school, year, instalment_no)
                   and workflow.invoice_issued(draft["uid"])
                   for draft in drafts for line in draft["lines"]):
                raise ValueError("该期已签发发票，请保留记录并复核差额。")
            _split_prior(value, reviews(workflow, component), terms)
            if instalment_no == 1 and any(
                _reserved(line, component, school, year, 2) and workflow.invoice_issued(draft["uid"])
                for draft in drafts for line in draft["lines"]
            ):
                raise ValueError("第 2 期已签发发票，请保留两期记录并复核差额。")
        elif any(line.get("school_id") == school and line["student_id"] == component["student_id"]
                 and line.get("commission_year") == year and workflow.invoice_issued(draft["uid"])
                 for draft in drafts for line in draft["lines"]):
            raise ValueError("该年度已签发发票，请保留记录并复核差额。")
        return value

    return workflow.repo.command(idempotency_key=key, command_type=REVIEW,
        aggregate_type="k12_commission_year", payload=value, actor_user_id=workflow.actor, operation=operation)


def candidates_for_component(workflow, terms, student, base, drafts, *, excluding_draft=None):
    rows = enrolments(workflow, student)
    split = split_instalments(workflow, terms)
    if not rows and not split:
        return None
    base = {**base, "annual_review": True}
    if split:
        base["split_instalments"] = True
    school = student.get("school_id") or workflow.target[1]
    saved = [fact for fact in reviews(workflow, student)
             if bool(fact.get("instalment_no")) == split]
    today = today_local()
    first = _commencement(workflow, student)
    deferred_start = workflow._deferral_start(student["component_uid"]) if hasattr(workflow, "_deferral_start") else None
    if not deferred_start and not split and not any(fact["year"] == today.year for fact in saved):
        inferred = automatic_review(workflow, terms, student, rows, today, first)
        if inferred:
            saved.append(inferred)
    if not saved:
        message = ("请核对两期的可申领日期、比例与所用凭证。" if split
                   else "请核对该年度在读年级及申领凭证。")
        return [{**base, "reason": message}]
    output = []
    for fact in saved:
        row = {**base, "school_id": school, "commission_year": fact["year"], "grade": fact["grade"]}
        instalment_no = fact.get("instalment_no")
        period = _period(fact["year"], instalment_no)
        matching = _covers_enrolment(rows, fact["day"], today)
        claimable_on = date.fromisoformat(fact["claimable_on"]) if split else None
        if split:
            row.update(instalment_no=instalment_no, claimable_on=fact["claimable_on"])
        reason = historic_gate(claimable_on.year if split else fact["year"], today, fact["history"])
        prior_portion = 0
        if not first or len(matching) != 1 or matching[0][3] != fact["enrolment_id"] or first["uid"] != fact["commencement_uid"]:
            reason = "在读或实际开学记录有变化，请重新核对。"
        elif deferred_start and (fact.get("commission_start") != deferred_start
                                 or first["actual_commencement_date"] < deferred_start):
            reason = "请按延期新版 CoE 重新核对入学及申领条件。"
        else:
            began = date.fromisoformat(deferred_start or first["actual_commencement_date"])
            day = date.fromisoformat(fact["day"])
            covered = (_split_term_covers(terms, began, day) and _within_first_twelve_months(began, claimable_on)
                       if split else term_covers(terms, began, day, fact["year"]))
            contract_day = began.isoformat() if split else fact["day"]
            if (fact["contract_uid"] != workflow.uid
                    or fact["contract_revision"] != terms.get("evidence_revision", terms["revision"])
                    or not covered
                    or (_other_matching_contract(workflow, contract_day) and not fact["contract_reviewed"])):
                reason = "该年度的适用合同待核对。"
        if not reason and any(
            _reserved(line, student, school, fact["year"], instalment_no)
            for draft in drafts if draft["uid"] != excluding_draft for line in draft["lines"]
        ):
            reason = ("该期已有申领草稿、发票或旧年度单据，请核对历史单据。" if split
                      else "该年度已有申领草稿或发票，请核对历史单据。")
        if not reason and split:
            try:
                prior_portion = _split_prior(fact, saved, terms)
            except ValueError as exc:
                reason = str(exc)
            if not reason and claimable_on > today:
                reason = f"第 {instalment_no} 期最早可于 {claimable_on.isoformat()} 申领。"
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
        if deferred_start:
            basis = workflow.deferral_tuition(terms, student["component_uid"], deferred_start, terms["period"],
                                             year=fact["year"], grade=fact["grade"])
            if not basis:
                output.append({**row, "reason": "请根据延期新版 CoE 重新核对该年度计佣学费。"})
                continue
            fee = {**basis, "status": "resolved"}
            row.update(commission_start=deferred_start, tuition_review=basis)
        else:
            fee = resolve_annual_tuition(workflow.db, school, fact["year"], fact["grade"])
        if fee["status"] != "resolved":
            output.append({**row, "reason":"该年度年级学费待核对或补充。"})
            continue
        rate = terms["rates"][fact["tier"]]
        if split:
            amounts = instalment_amount(fee["cents"], prior_portion, fact["portion"], rate, terms["gst"])
            row.update(instalment_prior_portion=prior_portion, instalment_portion=fact["portion"])
            if instalment_no == 2 and any(
                line.get("instalment_no") == 1
                and _reserved(line, student, school, fact["year"], 1)
                and (line.get("tuition_source", {}).get("cents") != fee["cents"]
                     or line["rate_basis_points"] != rate
                     or line.get("instalment_portion") != prior_portion)
                for draft in drafts if draft["uid"] != excluding_draft for line in draft["lines"]
            ):
                output.append({**row, "reason":"首期草稿或发票的学费、费率或比例已变化，请先核对首期及差额。"})
                continue
        else:
            amounts = annual_amount(fee["cents"], fact["portion"], rate, terms["gst"])
        if fact.get("automatic"):
            row["automatic"] = True
        if not amounts["gross_cents"]:
            output.append({**row,"reason":"计算后佣金金额为零。"})
            continue
        from revenue.institution_commission_draft import _digest
        row.update(uid=f'{student["component_uid"]}:{period}',academic_period=period,rate_basis_points=rate,
                   evidence=fact["reference"],tuition_source=fee, **amounts)
        row["revision"] = _digest([terms["revision"], fact, row])
        output.append(row)
    if split:
        reviewed = {fact["instalment_no"] for fact in saved}
        for instalment_no in sorted({1, 2} - reviewed):
            output.append({**base, "instalment_no": instalment_no,
                           "reason": f"请核对第 {instalment_no} 期可申领日期、比例与所用凭证。"})
    return output


def line_description(line, fallback_school=""):
    if not line.get("commission_year"):
        return None
    cents = line["tuition_cents"]
    rate = line["rate_basis_points"]
    parts = [line["student_name"], line["student_id"], line.get("school_name") or fallback_school,
             str(line["commission_year"]), line["grade"]]
    if line.get("instalment_no"):
        parts.append(f'Instalment {line["instalment_no"]} of 2')
    parts.extend((f"Tuition AUD {cents // 100:,}.{cents % 100:02d}", f"Commission {rate / 100:g}%"))
    return " | ".join(parts)
