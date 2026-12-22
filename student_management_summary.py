"""Batch-loaded, presentation-free summaries for the student management list."""

from __future__ import annotations

from dataclasses import dataclass
import json
import re
from typing import Iterable

from student_application_stage_distribution import load_application_stage_result_map
from workflow_projection import load_current_workflow_projection
from workflow_cutover import is_workflow_v2_active
from student_workflow_projection import load_student_workflow_projection_map


@dataclass(frozen=True)
class StudentManagementSummary:
    student_id: str
    student_name: str
    stage_key: str
    stage_label: str
    stage_order: int
    final_school_name: str = ""
    applying_year_level: str = ""
    created_at: str = ""
    offer_course_start_date: str = ""
    visa_grant_date: str = ""
    lifecycle_type: str | None = None
    planned_intake_display: str = ""


def planned_intake_display(raw, canonical=None):
    try:
        form = json.loads(raw or '{}')
    except (ValueError, TypeError):
        form = {}
    if not isinstance(form, dict):
        form = {}
    if canonical is not None:
        form = canonical
    year = str(form.get('preferred_intake_year') or '').strip()
    month = str(form.get('preferred_intake_term') or '').strip()
    valid_year = bool(re.fullmatch(r'20\d{2}', year))
    valid_month = month in {'02', '04', '07', '10'}
    if valid_year and valid_month:
        return f'{year}年{int(month)}月'
    if valid_year:
        return f'{year}年 · 月份待定'
    if valid_month:
        return f'年份待定 · {int(month)}月'
    return ""


def _rows(connection, sql, parameters=()):
    return [dict(row) for row in connection.execute(sql, tuple(parameters)).fetchall()]


def _table_exists(connection, table: str) -> bool:
    return bool(
        connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
        ).fetchone()
    )


def load_student_list_workflow_projection(connection):
    """Thin Student List adapter over the authoritative cycle projection."""
    return load_current_workflow_projection(connection)


def _management_stage(
    stage,
    lifecycle_item,
    has_cycle_schema: bool,
    outcome: str,
    has_visa: bool,
    final_school: str = "",
):
    """Present one canonical lifecycle without re-deriving its business stage."""
    state = getattr(lifecycle_item, "state", None)
    lifecycle_type = getattr(lifecycle_item, "cycle_type", None)
    business_type = getattr(lifecycle_item, "business_type", None) or lifecycle_type
    from cycle_closure import CLOSURE_LABELS
    if state == "closed" and CLOSURE_LABELS.get(lifecycle_item.stage_key) == lifecycle_item.stage_label:
        business_type = {
            "transfer_completed": "transfer", "progression_completed": "progression",
        }.get(lifecycle_item.stage_key, lifecycle_type)
        return lifecycle_item.stage_key, lifecycle_item.stage_label, lifecycle_item.stage_order, business_type
    if state in {"error", "needs_review"}:
        return (
            str(getattr(lifecycle_item, "stage_key", None) or stage.key or "workflow_error"),
            str(getattr(lifecycle_item, "stage_label", None) or stage.label or "申请阶段异常"),
            int(getattr(lifecycle_item, "stage_order", None) or stage.index or 999),
            lifecycle_type,
        )
    if state in {"contract_pending", "ready"} and lifecycle_type == "transfer":
        return (
            str(getattr(lifecycle_item, "stage_key", None) or state),
            str(getattr(lifecycle_item, "stage_label", None) or ""),
            int(getattr(lifecycle_item, "stage_order", 0) or 0),
            "transfer",
        )
    if state == "completed" and lifecycle_type == "transfer":
        school = (
            str(getattr(lifecycle_item, "final_school_name", None) or "").strip()
            or final_school
            or "最终学校待确认"
        )
        return "transfer_completed", f"转学完成 · {school}", 100, "transfer"
    if state == "active" and lifecycle_type == "transfer":
        label = str(getattr(lifecycle_item, "stage_label", None) or "继续办理")
        return (
            str(getattr(lifecycle_item, "stage_key", None) or "transfer_active"),
            label if label.startswith("转学中 · ") else f"转学中 · {label}",
            int(getattr(lifecycle_item, "stage_order", 0) or 0),
            "transfer",
        )
    if (not has_cycle_schema or state == "active") and stage.key:
        return (
            str(stage.key),
            str(stage.label or ""),
            int(stage.index or 0),
            business_type if state == "active" else None,
        )
    if not has_cycle_schema and stage.excluded_reason == "尚未生成家长表单 Link":
        return "not_started", "尚未开始申请", 0, None
    if state=='needs_review' and getattr(lifecycle_item,'stage_key',None)=='visa_case_cycle_unassigned':
        return lifecycle_item.stage_key,lifecycle_item.stage_label,lifecycle_item.stage_order,None
    if state == "closed" and lifecycle_type == "initial" and str(
        getattr(lifecycle_item, "outcome", None) or outcome
    ) == "completed":
        return "closed", "申请已结案", 100, "initial"
    if state == "closed" and getattr(lifecycle_item, "stage_key", None) in {
        "visa_granted", "visa_refused", "visa_withdrawn", "visa_result_needs_review",
    }:
        return (
            lifecycle_item.stage_key, lifecycle_item.stage_label,
            lifecycle_item.stage_order, lifecycle_type,
        )
    if state != "active":
        if state == "no_cycle":
            return (
                str(getattr(lifecycle_item, "stage_key", None) or "no_cycle"),
                str(
                    getattr(lifecycle_item, "stage_label", None)
                    or "尚未建立申请周期"
                ),
                0,
                None,
            )
        if state == "closed" and lifecycle_type == "transfer":
            if str(getattr(lifecycle_item, "outcome", None) or outcome) == "completed":
                school = final_school or "最终学校待确认"
                return "transfer_completed", f"转学完成 · {school}", 100, "transfer"
            return "transfer_closed", "转学已结案", 100, "transfer"
        if outcome in {"granted", "active"}:
            return "granted", "已下签", 100, lifecycle_type
        if outcome == "refused":
            return "refused", "已拒签", 100, lifecycle_type
        return "closed", "申请已结案", 100, lifecycle_type
    return "no_active_lifecycle", "No Active Lifecycle", 100, lifecycle_type


def _load_visa_grant_dates(connection, ids, placeholders, has_cycle_schema):
    visa_dates = {}
    if has_cycle_schema:
        visa_date_rows = _rows(
            connection,
            f"""SELECT cycle.student_id,decision.decision_date AS visa_grant_date
                  FROM visa_decision_events decision
                  JOIN application_cycles cycle ON cycle.id=decision.application_cycle_id
                 WHERE decision.decision_type='grant'
                   AND cycle.student_id IN ({placeholders})
                 ORDER BY decision.decision_date DESC,decision.id DESC""",
            ids,
        )
    else:
        visa_date_rows = _rows(
            connection,
            f"""SELECT student_id,visa_grant_date
                  FROM visas
                 WHERE student_id IN ({placeholders})
                   AND lower(COALESCE(visa_status,'')) IN ('granted','active')
                   AND COALESCE(visa_grant_date,'')<>''
                 ORDER BY visa_grant_date DESC,id DESC""",
            ids,
        )
    for row in visa_date_rows:
        visa_dates.setdefault(str(row["student_id"]), str(row["visa_grant_date"] or ""))
    from visa_document_lifecycle import student_grant_date_map
    visa_dates.update(student_grant_date_map(connection, ids))
    return visa_dates


def load_student_management_summary_map(
    connection,
    student_ids: Iterable[str],
    *,
    read_context=None,
    include_visa_grant_date=True,
) -> dict[str, StudentManagementSummary]:
    ids = tuple(dict.fromkeys(str(value) for value in student_ids))
    if not ids:
        return {}
    placeholders = ",".join("?" for _ in ids)
    student_columns = {row[1] for row in connection.execute('PRAGMA table_info(students)')}
    form_sql = 'form_data_json' if 'form_data_json' in student_columns else "'{}' AS form_data_json"
    intake_columns = {'preferred_intake_year', 'preferred_intake_term'} <= student_columns
    intake_sql = ',preferred_intake_year,preferred_intake_term' if intake_columns else ''
    students = _rows(
        connection,
        f"""SELECT student_id,passport_first_name,passport_last_name,
                   applying_year_level,created_date,{form_sql}{intake_sql}
              FROM students
             WHERE COALESCE(deleted_at,'')='' AND student_id IN ({placeholders})""",
        ids,
    )
    has_cycle_schema = is_workflow_v2_active(connection)
    lifecycle_projection = (
        load_student_workflow_projection_map(connection, ids, read_context=read_context)
        if _table_exists(connection, "application_cycles") else {}
    )
    if not has_cycle_schema:
        lifecycle_projection = {
            student_id: item
            for student_id, item in lifecycle_projection.items()
            if getattr(item, "cycle_type", None) == "transfer"
        }
    stages = load_application_stage_result_map(
        connection, ids,
        workflow_projection_map=lifecycle_projection if has_cycle_schema else None,
        read_context=read_context,
    )
    offer_columns = {str(row[1]) for row in connection.execute("PRAGMA table_info('offers')")}
    course_start_sql = "o.course_start_date" if "course_start_date" in offer_columns else "NULL AS course_start_date"
    if has_cycle_schema:
        from canonical_acceptance import active_acceptance_predicate

        active_acceptance = active_acceptance_predicate(connection, alias="acceptance")
        accepted_rows = _rows(
            connection,
            f"""SELECT cycle.student_id,acceptance.school_name_snapshot AS school_name,
                       {course_start_sql}
                  FROM application_cycles cycle
                  JOIN cycle_final_acceptances acceptance
                    ON acceptance.application_cycle_id=cycle.id
                  LEFT JOIN offer_received_events event
                    ON event.id=acceptance.offer_received_event_id
                  LEFT JOIN offers o ON o.id=event.legacy_offer_id
                 WHERE cycle.student_id IN ({placeholders})
                   AND {active_acceptance}
                 ORDER BY CASE cycle.status WHEN 'active' THEN 0 ELSE 1 END,
                          cycle.sequence_no DESC,cycle.id DESC""",
            ids,
        )
    else:
        accepted_rows = _rows(
            connection,
            f"""SELECT a.student_id,o.school_name,{course_start_sql}
                  FROM student_offer_acceptances a
                  JOIN offers o ON o.id=a.offer_id AND o.student_id=a.student_id
                 WHERE a.student_id IN ({placeholders})""",
            ids,
        )
    accepted = {}
    for row in accepted_rows:
        accepted.setdefault(str(row["student_id"]), row)
    visa_dates = (
        _load_visa_grant_dates(connection, ids, placeholders, has_cycle_schema)
        if include_visa_grant_date else {}
    )
    visa_case_columns = {str(row[1]) for row in connection.execute("PRAGMA table_info('visa_cases')")}
    final_result_sql = "final_result" if "final_result" in visa_case_columns else "NULL AS final_result"
    archived_at_sql = "archived_at" if "archived_at" in visa_case_columns else "NULL AS archived_at"
    updated_at_sql = "COALESCE(updated_at,'')" if "updated_at" in visa_case_columns else "''"
    outcomes = {}
    if has_cycle_schema:
        for row in _rows(
            connection,
            f"""SELECT student_id,outcome FROM application_cycles
                  WHERE student_id IN ({placeholders}) AND status='closed'
                  ORDER BY sequence_no DESC,id DESC""",
            ids,
        ):
            outcomes.setdefault(str(row["student_id"]), str(row["outcome"] or "").casefold())
    else:
        for row in _rows(
            connection,
            f"""SELECT student_id,result_status,{final_result_sql},{archived_at_sql}
                  FROM visa_cases
                 WHERE student_id IN ({placeholders})
                 ORDER BY {updated_at_sql} DESC,id DESC""",
            ids,
        ):
            outcomes.setdefault(
                str(row["student_id"]),
                str(row.get("final_result") or row.get("result_status") or ("closed" if row.get("archived_at") else "")).strip().casefold(),
            )

    transfer_year_levels = {}
    transfer_columns = {
        str(row[1]) for row in connection.execute("PRAGMA table_info('transfer_cases')")
    }
    if has_cycle_schema and {"v2_version", "application_year_level"}.issubset(
        transfer_columns
    ):
        for row in _rows(
            connection,
            f"""SELECT cycle.student_id,transfer.application_year_level
                  FROM application_cycles AS cycle
                  JOIN transfer_cases AS transfer
                    ON transfer.case_id=cycle.source_student_case_id
                 WHERE cycle.student_id IN ({placeholders})
                   AND cycle.cycle_type='transfer' AND transfer.v2_version=2
                 ORDER BY CASE cycle.status WHEN 'active' THEN 0 ELSE 1 END,
                          cycle.sequence_no DESC,cycle.id DESC""",
            ids,
        ):
            transfer_year_levels.setdefault(
                str(row["student_id"]), str(row["application_year_level"] or "")
            )

    summaries = {}
    for student in students:
        student_id = str(student["student_id"])
        stage = stages[student_id]
        lifecycle_item = lifecycle_projection.get(student_id)
        final_offer = accepted.get(student_id, {})
        stage_key, stage_label, stage_order, lifecycle_type = _management_stage(
            stage,
            lifecycle_item,
            has_cycle_schema,
            outcomes.get(student_id, ""),
            student_id in visa_dates,
            str(final_offer.get("school_name") or ""),
        )
        review_current=stage_key in {'visa_result_needs_review','visa_case_cycle_unassigned'}
        name = " ".join(
            value for value in (
                str(student.get("passport_first_name") or "").strip(),
                str(student.get("passport_last_name") or "").strip(),
            ) if value
        ) or student_id
        summaries[student_id] = StudentManagementSummary(
            student_id=student_id,
            student_name=name,
            stage_key=stage_key,
            stage_label=stage_label,
            stage_order=stage_order,
            final_school_name=str(final_offer.get("school_name") or ""),
            applying_year_level=transfer_year_levels.get(
                student_id, str(student.get("applying_year_level") or "")
            ),
            created_at=str(student.get("created_date") or ""),
            planned_intake_display=planned_intake_display(student.get('form_data_json'), student if intake_columns else None),
            offer_course_start_date=str(final_offer.get("course_start_date") or ""),
            visa_grant_date="" if review_current else visa_dates.get(student_id, ""),
            lifecycle_type=lifecycle_type,
        )
    return summaries
