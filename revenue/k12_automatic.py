"""Supply an annual commission review from verified, independently linked CRM facts."""

from datetime import date
import re

from revenue.k12_tuition import resolve_annual_tuition


_GRADE = re.compile(r"year\s*(1[0-2]|[1-9])", re.I)
_COMMENCEMENT_ONLY = re.compile(
    r"(?:(?:the )?student )?(?:must have )?commenced(?: at least (\d{1,3}) days? ago)?"
)
_NO_EXTRA_CONDITIONS = frozenset({"none", "nil", "no additional conditions", "无", "无附加条件"})


def _grade(value):
    text = " ".join(str(value or "").split())
    match = _GRADE.fullmatch(text)
    if match:
        return f"Year {match[1]}"
    if text.casefold() in {"prep", "foundation", "kindergarten", "prep / foundation"}:
        return "Prep / Foundation"
    return None


def _verified_enrolment(db, student, school, enrolment_id, commencement, today):
    columns = {row[1] for row in db.execute("PRAGMA table_info(student_school_enrolments)")}
    if not {"application_cycle_id", "confirmed_by", "confirmed_at"} <= columns:
        return None
    return db.execute(
        """SELECT e.year_level_snapshot, attendance.uid
           FROM student_school_enrolments e
           JOIN revenue_enrolment_components ec ON ec.id=?
           JOIN revenue_commercial_cases c ON c.id=ec.commercial_case_id AND c.student_id=e.student_id
           JOIN revenue_commencement_facts f ON f.enrolment_component_id=ec.id
           JOIN revenue_documents attendance ON attendance.id=f.evidence_document_id
           WHERE e.id=? AND e.school_id=? AND e.student_id=? AND e.status='active'
             AND e.enrolment_role='current' AND e.confirmed_by IS NOT NULL
             AND COALESCE(e.confirmed_at,'') <> ''
             AND substr(e.start_date,1,4)=substr(f.actual_commencement_date,1,4)
             AND e.start_date<=f.actual_commencement_date AND (e.end_date IS NULL OR e.end_date>=?)
             AND f.uid=? AND f.status='confirmed' AND f.actual_commencement_date=?
             AND (e.application_cycle_id IS NULL OR e.application_cycle_id=c.application_cycle_id)
             AND (ec.school_enrolment_id=e.id OR
                  (ec.school_enrolment_id IS NULL AND e.application_cycle_id=c.application_cycle_id))""",
        (student["component_id"], enrolment_id, school, student["student_id"], today.isoformat(),
         commencement["uid"], commencement["actual_commencement_date"]),
    ).fetchone()


def _full_year_tuition(db, component_id, year, expected_cents):
    records = db.execute(
        """SELECT tuition.uid, tuition.tuition_cents, evidence.uid, NOT EXISTS(
                  SELECT 1 FROM revenue_tuition_adjustments a WHERE a.tuition_fact_id=tuition.id
                    AND a.commission_effect='reduces_base' AND a.amount_cents>0)
           FROM revenue_tuition_facts tuition
           LEFT JOIN revenue_documents evidence ON evidence.id=tuition.evidence_document_id
           WHERE tuition.enrolment_component_id=? AND tuition.status='active'
             AND tuition.academic_period IN ('year_1','first_year',?)
             AND tuition.fee_component IN ('tuition','tuition_international')
             AND tuition.currency_code='AUD' AND tuition.authority_level IN ('official','manual')
             AND tuition.confirmed_by IS NOT NULL""",
        (component_id, f"annual_{year}"),
    ).fetchall()
    if len(records) != 1:
        return None
    uid, cents, evidence_uid, no_reduction = records[0]
    return (uid, evidence_uid) if cents == expected_cents and evidence_uid and no_reduction else None


def automatic_review(workflow, terms, student, rows, today, first):
    """Use confirmed current-year facts to avoid a redundant annual approval.

    The caller applies applicable contract dates, time windows and duplicate
    checks. Unstructured terms and historical information still need review.
    """
    if (not first or workflow.target[0] not in {"school", "authority"}
            or workflow.target[0:2] == ("authority", "ACT")
            or terms["period"] not in {"first_year", "each_year"} or terms.get("payment_mode")
            or terms.get("claim_instalments") or terms.get("registration_required")
            or len(terms["rates"]) != 1):
        return None
    conditions = " ".join(str(terms.get("conditions") or "").casefold().strip().split()).rstrip(".。")
    commencement_rule = _COMMENCEMENT_ONLY.fullmatch(conditions)
    if conditions not in _NO_EXTRA_CONDITIONS and not commencement_rule:
        return None
    recorded_days = terms.get("commencement_days")
    if (commencement_rule and commencement_rule[1] is not None and recorded_days is not None
            and int(commencement_rule[1]) != recorded_days):
        return None
    first_day = first["actual_commencement_date"]
    try:
        began = date.fromisoformat(first_day)
    except (TypeError, ValueError):
        return None
    if began.year != today.year or began > today:
        return None

    matching = [row for row in rows if row[0] and row[0] <= first_day <= (row[1] or today.isoformat())]
    if len(matching) != 1:
        return None
    school = student.get("school_id") or workflow.target[1]
    enrolment_id = matching[0][3]
    evidence = _verified_enrolment(workflow.db, student, school, enrolment_id, first, today)
    if not evidence or (grade := _grade(evidence[0])) is None:
        return None
    fee = resolve_annual_tuition(workflow.db, school, began.year, grade)
    if fee["status"] != "resolved":
        return None
    tuition = _full_year_tuition(workflow.db, student["component_id"], began.year, fee["cents"])
    if tuition is None:
        return None

    tuition_uid, tuition_evidence = tuition
    return {
        "automatic": True, "year": began.year, "day": first_day, "grade": grade, "portion": 10000,
        "reference": f"开学凭证 {evidence[1]} · 学费凭证 {tuition_evidence}",
        "history": "", "tier": next(iter(terms["rates"])), "school_id": school,
        "student_id": student["student_id"], "contract_uid": workflow.uid,
        "contract_revision": terms.get("evidence_revision", terms["revision"]),
        "enrolment_id": enrolment_id, "commencement_uid": first["uid"], "contract_reviewed": False,
        "tuition_fact_uid": tuition_uid,
    }
