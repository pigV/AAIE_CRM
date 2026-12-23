"""Resolve school commission ownership from the exact CRM application round."""

import json

from student_category import category_for_student, LOCAL_COMMISSION_MESSAGE, REVIEW_MESSAGE as CATEGORY_REVIEW_MESSAGE

REVIEW_REQUIRED = "school_commission_round_review_required"
REVIEW_MESSAGE = "申请轮次的业务归属不明确或存在冲突，请人工核对后再处理新增学校佣金。"
INTAKE_BUSINESS_TYPES = {
    "ordinary_new_application": "initial",
    "new_student_transfer": "transfer",
    "new_student_progression": "progression",
}
TRANSFER_MESSAGE = "本轮为转学，学校佣金为零，不可新增佣金申领。"


def _record(connection, query, params):
    cursor = connection.execute(query, params)
    row = cursor.fetchone()
    return dict(zip((field[0] for field in cursor.description), row)) if row else {}


def school_commission_round(connection, cycle_id, student_id):
    """Return the confirmed business type, or None when its ownership is unclear."""
    cycle = _record(connection, "SELECT * FROM application_cycles WHERE id=? AND student_id=?", (cycle_id, student_id))
    if not cycle:
        return None
    from cycle_closure import available

    if available(connection) and connection.execute(
        """SELECT 1 FROM application_cycle_closures
            WHERE application_cycle_id=? AND result='transfer_completed' AND source='staff'""",
        (cycle_id,),
    ).fetchone():
        return "transfer"
    kind = cycle["cycle_type"]
    if cycle.get("education_stream") not in (None, "school_education") or kind in ("transfer", "progression"):
        return kind
    if kind != "initial":
        return None

    token = cycle.get("parent_form_token")
    parent = {}
    if token:
        parent = _record(
            connection,
            "SELECT student_id,intake_type FROM parent_form_tokens WHERE token=?",
            (token,),
        )
        if parent.get("student_id") != student_id or parent.get("intake_type") not in INTAKE_BUSINESS_TYPES:
            return None

    student = _record(connection, "SELECT * FROM students WHERE student_id=?", (student_id,))
    source_token = student.get("source_token")
    manual_intent = None
    if cycle.get("sequence_no") == 1:
        try:
            profile = json.loads(student.get("form_data_json") or "{}")
        except (TypeError, ValueError):
            profile = {}
        if isinstance(profile, dict):
            manual_intent = profile.get("manual_application_intent")
    manual_source = source_token in (None, "", "manual")
    if not parent and (not manual_source or manual_intent not in ("initial", "transfer", "progression")):
        return None

    if cycle.get("source_student_case_id") is not None:
        return None
    if parent:
        parent_kind = INTAKE_BUSINESS_TYPES[parent["intake_type"]]
        if manual_intent in ("initial", "transfer", "progression") and manual_intent != parent_kind:
            return None
        return parent_kind
    return manual_intent


def category_commission_block(connection, cycle_id, student_id):
    category = category_for_student(connection, student_id, cycle_id)
    if category == "review":
        return CATEGORY_REVIEW_MESSAGE
    if category == "local":
        return LOCAL_COMMISSION_MESSAGE
    return ""


def school_commission_claim_block(connection, cycle_id, student_id):
    category_block = category_commission_block(connection, cycle_id, student_id)
    if category_block:
        return category_block
    kind = school_commission_round(connection, cycle_id, student_id)
    if kind == "transfer":
        return TRANSFER_MESSAGE
    if kind is None:
        return REVIEW_MESSAGE
    return ""
