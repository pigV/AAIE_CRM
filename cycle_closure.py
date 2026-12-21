"""Application-round closure, distinct from the result of an individual Visa Case."""

import json
from datetime import date, datetime
from zoneinfo import ZoneInfo

from application_cycle import close_cycle


CLOSURE_LABELS = {
    "visa_granted": "成功结案 · 已下签",
    "admission_completed": "成功结案 · 入学成功",
    "transfer_completed": "成功结案 · 转学成功",
    "progression_completed": "成功结案 · 升学成功",
    "visa_refused": "失败结案 · 已拒签",
    "family_abandoned": "失败结案 · 家长放弃",
    "other_failure": "失败结案 · 其他",
}


def available(connection):
    sql = "SELECT 1 FROM sqlite_master WHERE type='table' AND name='application_cycle_closures'"
    return (connection.one(sql) if hasattr(connection, "one") else connection.execute(sql).fetchone()) is not None


def closure_counts(connection):
    if not available(connection):
        return {}
    return dict(connection.execute("""
        SELECT closure.result,count(*)
          FROM application_cycle_closures closure
          JOIN application_cycles cycle ON cycle.id=closure.application_cycle_id
          JOIN students student ON student.student_id=cycle.student_id
         WHERE coalesce(student.deleted_at,'')='' AND cycle.status='closed'
           AND NOT EXISTS (
               SELECT 1 FROM application_cycles other
                WHERE other.student_id=cycle.student_id AND other.id<>cycle.id
                  AND (other.status='active' OR other.sequence_no>cycle.sequence_no)
           )
         GROUP BY closure.result
    """))


def visa_scope_cases(connection, cycle_id, student_id):
    cursor = connection.execute(
        """SELECT visa.* FROM visa_cases visa
            JOIN application_cycles cycle ON cycle.id=visa.application_cycle_id
                                        AND cycle.student_id=visa.student_id
           WHERE cycle.id=? AND cycle.student_id=?
           ORDER BY visa.id""", (cycle_id, student_id)
    )
    fields = [column[0] for column in cursor.description]
    return [dict(zip(fields, row)) for row in cursor]


def visa_scope_review(connection, cycle_id):
    row = connection.execute(
        """SELECT visa_case_ids_json,reviewed_case_ids_json FROM application_cycle_visa_scope_reviews
           WHERE application_cycle_id=? ORDER BY id DESC LIMIT 1""", (cycle_id,)
    ).fetchone()
    return tuple(tuple(json.loads(value)) for value in row) if row else None


def confirm_visa_scope(connection, cycle_id, student_id, case_ids, actor_id, stamp):
    owner = connection.execute(
        "SELECT 1 FROM application_cycles WHERE id=? AND student_id=? AND status='active'",
        (cycle_id, student_id),
    ).fetchone()
    if not owner:
        raise ValueError("当前申请轮次已变化，请刷新后再核对签证范围。")
    selected = tuple(sorted(set(map(int, case_ids))))
    eligible = {case["id"] for case in visa_scope_cases(connection, cycle_id, student_id)
                if not case["archived_at"]}
    if not set(selected) <= eligible:
        raise ValueError("所选签证必须属于本学生的当前申请轮次。")
    considered = tuple(sorted(eligible))
    if (selected, considered) != visa_scope_review(connection, cycle_id):
        connection.execute(
            """INSERT INTO application_cycle_visa_scope_reviews
                 (application_cycle_id,visa_case_ids_json,reviewed_case_ids_json,confirmed_by,confirmed_at)
               VALUES(?,?,?,?,?)""", (cycle_id, json.dumps(selected), json.dumps(considered), actor_id, stamp),
        )
    return reconcile_visa_cycle(connection, cycle_id, actor_id, stamp)


def record_closure(connection, cycle_id, result, source, actor_id, stamp, *, note=""):
    outcome = {
        "visa_granted": "granted", "visa_refused": "refused",
        "family_abandoned": "withdrawn", "other_failure": "cancelled",
        "admission_completed": "completed", "transfer_completed": "completed",
        "progression_completed": "completed",
    }[result]
    stored = connection.execute(
        "SELECT result FROM application_cycle_closures WHERE application_cycle_id=?", (cycle_id,)
    ).fetchone()
    if stored:
        if stored[0] != result:
            raise ValueError("本申请轮次已结案，需先核对原结案结果。")
        return False
    current = connection.execute(
        "SELECT status,student_id,source_student_case_id FROM application_cycles WHERE id=?", (cycle_id,)
    ).fetchone()
    if not current or current[0] != "active":
        raise ValueError("本申请轮次已结束，请刷新后核对。")
    note = note.strip()
    if result == "other_failure" and not note:
        raise ValueError("请填写其他失败的具体原因。")
    connection.execute(
        """INSERT INTO application_cycle_closures
             (application_cycle_id,result,source,note,actor_user_id,closed_at)
           VALUES(?,?,?,?,?,?)""", (cycle_id, result, source, note, actor_id, stamp),
    )
    case_id = current[2]
    active_case = case_id and connection.execute(
        "SELECT 1 FROM student_cases WHERE id=? AND student_id=? AND active_slot=1",
        (case_id, current[1]),
    ).fetchone()
    if active_case and outcome in {"granted", "completed"}:
        from student_lifecycle.commands import complete_operational_case
        complete_operational_case(connection, case_id=case_id, actor_user_id=actor_id,
                                  idempotency_key=f"uniform-closure:{cycle_id}", occurred_at=stamp)
    if active_case and outcome in {"withdrawn", "cancelled", "refused"}:
        from student_lifecycle.adapters import ApplicationCycleGateway
        from student_lifecycle.commands import cancel_lifecycle
        cancel_lifecycle(connection, ApplicationCycleGateway(), case_id=case_id,
                         actor_user_id=actor_id, reason=note or CLOSURE_LABELS[result],
                         idempotency_key=f"uniform-closure:{cycle_id}", occurred_at=stamp,
                         cycle_outcome=outcome)
    else:
        close_cycle(connection, cycle_id, outcome, stamp, actor_id, "系统：签证结果" if source == "visa" else None)
    if active_case:
        connection.execute(
            "UPDATE transfer_cases SET workflow_state=?,updated_at=? WHERE case_id=?",
            ("completed" if outcome in {"granted", "completed"} else "cancelled", stamp, case_id),
        )
    if result == "family_abandoned":
        from application_withdrawal import record_completed_withdrawal
        record_completed_withdrawal(connection, student_id=current[1], cycle_id=cycle_id,
                                    actor_id=actor_id, actor_name=None,
                                    reason=note or "家长放弃", stage=CLOSURE_LABELS[result], timestamp=stamp)
    return True


def reconcile_visa_cycle(connection, cycle_id, actor_id, stamp):
    """Close only against current official case results and exact grant letters."""
    if not cycle_id or not available(connection):
        return False
    owner = connection.execute(
        "SELECT student_id FROM application_cycles WHERE id=? AND status='active'", (cycle_id,)
    ).fetchone()
    if not owner:
        return False
    from dashboard_visa_metrics import is_student_visa_case
    from visa_business_state import has_confirmed_current_grant, resolve_case_state
    from visa_document_lifecycle import active_documents

    cases = {case["id"]: case for case in visa_scope_cases(connection, cycle_id, owner[0])
             if not case["archived_at"]}
    review = visa_scope_review(connection, cycle_id)
    if review is None:
        if len(cases) != 1 or not is_student_visa_case(next(iter(cases.values()))):
            return False
        selected = tuple(cases)
    else:
        selected, considered = review
        if considered != tuple(sorted(cases)):
            return False
    if not selected or any(case_id not in cases for case_id in selected):
        return False
    scoped = tuple(cases[case_id] for case_id in selected)
    results = tuple(resolve_case_state(connection, case)["result"] for case in scoped)
    if results == ("Refused",):
        return record_closure(connection, cycle_id, "visa_refused", "visa", actor_id, stamp)
    if not all(result == "Granted" for result in results):
        return False
    for case in scoped:
        letters = [document for document in active_documents(connection, case["id"])
                   if document["authority_category"] == "grant_letter"]
        if not has_confirmed_current_grant(connection, case, letters):
            return False
    return record_closure(connection, cycle_id, "visa_granted", "visa", actor_id, stamp)


def active_cycle_for_closure(connection, cycle_id, student_id):
    cursor = connection.execute(
        """SELECT cycle.*,token.intake_type FROM application_cycles cycle
              LEFT JOIN parent_form_tokens token ON token.token=cycle.parent_form_token
             WHERE cycle.id=? AND cycle.student_id=? AND cycle.status='active'""", (cycle_id, student_id),
    )
    row = cursor.fetchone()
    if not row:
        raise ValueError("当前申请轮次已结束或归属已变化。")
    return dict(zip((field[0] for field in cursor.description), row))


def closure_business_type(cycle):
    return "transfer" if cycle.get("intake_type") == "new_student_transfer" else cycle["cycle_type"]


def confirm_transfer_letter(connection, cycle_id, student_id, document_id, former_school, destination,
                            issued, effective, actor_id, stamp):
    cycle = active_cycle_for_closure(connection, cycle_id, student_id)
    if closure_business_type(cycle) != "transfer":
        raise ValueError("转学确认信必须关联本学生当前转学业务。")
    if not connection.execute(
        """SELECT 1 FROM student_documents document JOIN coe_oshc record
             ON record.student_id=document.student_id AND record.file_path=document.file_path
            WHERE document.id=? AND document.student_id=? AND record.application_cycle_id=?
              AND record.document_kind='ConfirmationOfTransfer'
              AND document.document_type='ConfirmationOfTransfer'
              AND document.is_active=1 AND document.document_status='active' AND document.voided_at IS NULL""",
        (document_id, student_id, cycle_id),
    ).fetchone():
        raise ValueError("请选择属于本轮的有效正式转学确认信。")
    public = connection.execute(
        """SELECT count(*) FROM schools WHERE id IN (?,?) AND lower(sector_key)='public'
             AND coalesce(deleted_at,'')=''""", (former_school, destination),
    ).fetchone()[0]
    if public != 2:
        raise ValueError("请核对确认信上的两所公校。")
    issued_date, effective_date = date.fromisoformat(issued), date.fromisoformat(effective)
    if issued_date > effective_date or issued_date > datetime.now(ZoneInfo("Australia/Melbourne")).date():
        raise ValueError("请核对签发日期和转学生效日期。")
    values = (former_school, destination, issued_date.isoformat(), effective_date.isoformat())
    existing = connection.execute(
        """SELECT former_school_id,destination_school_id,issued_date,effective_date
             FROM transfer_confirmation_reviews WHERE application_cycle_id=? AND student_document_id=?""",
        (cycle_id, document_id),
    ).fetchone()
    if existing:
        if tuple(existing) != values:
            raise ValueError("该确认信已有正式审核记录，请先核对原记录。")
        return False
    if reviewed_transfer_letter(connection, cycle_id):
        raise ValueError("本轮已有有效的转学确认信，请先核对原记录。")
    connection.execute(
        """INSERT INTO transfer_confirmation_reviews
             (application_cycle_id,student_document_id,former_school_id,destination_school_id,
              issued_date,effective_date,reviewed_by,reviewed_at)
           VALUES(?,?,?,?,?,?,?,?)""", (cycle_id, document_id, *values, actor_id, stamp),
    )
    return True


def reviewed_transfer_letter(connection, cycle_id):
    return reviewed_transfer_letters(connection, (cycle_id,)).get(cycle_id)


def reviewed_transfer_letters(connection, cycle_ids):
    if not cycle_ids:
        return {}
    marks = ",".join("?" for _ in cycle_ids)
    cursor = connection.execute(
        f"""SELECT review.*,school.school_name FROM transfer_confirmation_reviews review
              JOIN student_documents file ON file.id=review.student_document_id
              JOIN schools school ON school.id=review.destination_school_id
             WHERE review.application_cycle_id IN ({marks}) AND file.document_type='ConfirmationOfTransfer'
               AND file.is_active=1 AND file.document_status='active' AND file.voided_at IS NULL
             ORDER BY review.id DESC""", tuple(cycle_ids),
    )
    result = {}
    columns = [column[0] for column in cursor.description]
    for values in cursor:
        row = dict(zip(columns, values))
        result.setdefault(row["application_cycle_id"], row)
    return result


def staff_close_application(connection, cycle_id, student_id, result, actor_id, stamp,
                            *, note, visa_not_required=False, local_transfer=False):
    cycle = active_cycle_for_closure(connection, cycle_id, student_id)
    business_type = closure_business_type(cycle)
    if result in {"family_abandoned", "other_failure"}:
        return record_closure(connection, cycle_id, result, "staff", actor_id, stamp, note=note)
    expected = {"transfer": "transfer_completed", "progression": "progression_completed"}.get(business_type)
    if not expected or expected != result or not visa_not_required:
        raise ValueError("请确认本轮申请类型及是否无需办理签证。")
    all_cases = {case["id"] for case in visa_scope_cases(connection, cycle_id, student_id)
                 if not case["archived_at"]}
    review = visa_scope_review(connection, cycle_id)
    if all_cases and (review != ((), tuple(sorted(all_cases)))):
        raise ValueError("本轮仍有签证案件，请先在签证范围中核对。")

    if business_type == "transfer":
        approved = reviewed_transfer_letter(connection, cycle_id)
        coe = connection.execute(
            """SELECT 1 FROM transfer_coe_confirmations confirmation
                JOIN cycle_final_acceptances acceptance ON acceptance.id=confirmation.final_acceptance_id
                  AND acceptance.application_cycle_id=confirmation.application_cycle_id
                JOIN student_documents file ON file.id=confirmation.document_id
               WHERE confirmation.application_cycle_id=? AND confirmation.status='confirmed'
                 AND acceptance.acceptance_status='active' AND file.is_active=1
                 AND file.document_status='active' AND file.voided_at IS NULL""",
            (cycle_id,),
        ).fetchone()
        if coe is None and cycle["cycle_type"] == "initial":
            from final_school_coe import current_school_coe_rows, evidence_snapshot
            coe = any(row["evidence_snapshot"] == evidence_snapshot(row)
                      for row in current_school_coe_rows(connection, (cycle_id,)))
        local_school = local_transfer and connection.execute(
            """SELECT 1 FROM student_school_enrolments
                WHERE application_cycle_id=? AND student_id=? AND lifecycle_context='transfer'
                  AND enrolment_role IN ('current','upcoming') AND status='active' AND confirmed_at IS NOT NULL""",
            (cycle_id, student_id),
        ).fetchone()
        if not (approved or coe or local_school):
            raise ValueError("未找到本轮已确认的转学学校、CoE 或正式转学确认信。")
    else:
        local_school = False
        if not connection.execute(
            """SELECT 1 FROM progression_pathway_acceptances pathway
                JOIN progression_pathway_components component ON component.pathway_id=pathway.id
                LEFT JOIN progression_document_links link ON link.id=component.coe_document_link_id
                LEFT JOIN student_documents file ON file.id=link.student_document_id
               WHERE pathway.application_cycle_id=? AND pathway.status='accepted'
                 AND component.active_final=1 AND component.component_role='required'
               GROUP BY pathway.id
               HAVING count(*)=sum(CASE WHEN link.document_role='coe' AND link.status='confirmed'
                   AND link.is_current=1 AND file.is_active=1 AND file.document_status='active'
                   AND file.voided_at IS NULL THEN 1 ELSE 0 END)""",
            (cycle_id,),
        ).fetchone():
            raise ValueError("请先确认本轮升学 CoE。")
    if not local_school:
        from student_lifecycle.module_dispositions import load_module_dispositions
        dispositions = load_module_dispositions(connection, cycle_id)
        if not all(module in dispositions and dispositions[module].disposition == "existing"
                   for module in ("visa", "oshc")) and not note.strip():
            raise ValueError("未找到本轮沿用的签证或 OSHC 记录，请填写原因后继续。")
    return record_closure(connection, cycle_id, result, "staff", actor_id, stamp, note=note)
