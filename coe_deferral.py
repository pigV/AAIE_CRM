"""Explicit CoE and CAAW revisions within an existing application cycle."""
from datetime import date
from pathlib import Path

from current_coe_evidence import read_course_evidence
from revenue.school_courses import _provider_school_key

PARTS = {"COE": ("COE",), "CAAW": ("CAAW",), "COE_CAAW": ("COE", "CAAW")}
DATES = {
    "COE": ("coe_start_date", "coe_end_date"),
    "CAAW": ("caaw_welfare_start_date", "caaw_welfare_end_date"),
}


def available(connection):
    return connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='coe_document_deferrals'"
    ).fetchone() is not None


def replacements(connection, student_id):
    if not available(connection):
        return {}
    return {(previous, role): successor for previous, role, successor in connection.execute(
        """SELECT v.previous_id,v.document_role,v.replacement_id
             FROM coe_document_deferrals v JOIN coe_oshc coe ON coe.id=v.previous_id
            WHERE coe.student_id=?""", (student_id,),
    )}


def require_source(connection, student_id, record_id, kind):
    if not available(connection):
        raise ValueError("延期入学功能尚未完成数据库升级。")
    source = connection.execute(
        """SELECT coe.*,cycle.status AS cycle_status FROM coe_oshc coe
             JOIN application_cycles cycle ON cycle.id=coe.application_cycle_id AND cycle.student_id=coe.student_id
            WHERE coe.id=? AND coe.student_id=? AND coe.file_path<>''""", (record_id, student_id),
    ).fetchone()
    if source is None or source["cycle_status"] != "active":
        raise ValueError("请先核对原件所属的有效申请轮次。")
    parts = PARTS.get(kind, ())
    if not parts or not set(parts) <= set(PARTS.get(source["document_kind"], ())):
        raise ValueError("请选择原件对应的 CoE 或 CAAW。")
    history = replacements(connection, student_id)
    if any((int(record_id), part) in history for part in parts) or (
        "COE" in parts and int(record_id) in read_course_evidence(connection, student_id=student_id).historical
    ):
        raise ValueError("所选文件已有新版，请刷新后从当前版本办理。")
    attachment = connection.execute(
        """SELECT 1 FROM student_documents WHERE file_path=? AND student_id=? AND is_active=1
              AND document_status='active' AND voided_at IS NULL""", (source["file_path"], student_id),
    ).fetchone()
    if not attachment or not Path(source["file_path"]).is_file():
        raise ValueError("无法读取原文件，请先核对附件。")
    return source


def reviewed_fields(source, kind, form):
    provider = str(form.get("coe_provider") or "").strip()
    if not provider or len(provider) > 300:
        raise ValueError("请核对新版文件的签发机构。")
    previous_provider = source["coe_provider"] or source["school_name"]
    if previous_provider and _provider_school_key(previous_provider) != _provider_school_key(provider):
        raise ValueError("新版签发机构与原件不一致，请先核对文件归属。")
    fields = {"coe_provider": provider}
    for role in PARTS[kind]:
        start, end = DATES[role]
        try:
            start_day = date.fromisoformat(str(form.get(start) or ""))
            end_day = date.fromisoformat(str(form.get(end) or ""))
        except ValueError as error:
            raise ValueError(f"请核对 {role} 的开始日期和结束日期。") from error
        if end_day < start_day:
            raise ValueError(f"{role} 的结束日期不能早于开始日期。")
        fields.update({start: start_day.isoformat(), end: end_day.isoformat()})
    if "COE" in PARTS[kind]:
        course = str(form.get("coe_course") or "").strip()
        previous_course = " ".join((source["coe_course"] or "").casefold().split())
        if not course or len(course) > 300 or (previous_course and previous_course != " ".join(course.casefold().split())):
            raise ValueError("请核对新版 CoE 的课程是否与原件一致。")
        fields["coe_course"] = course
        if form.get("coe_issued_date"):
            fields["coe_issued_date"] = date.fromisoformat(form["coe_issued_date"]).isoformat()
    return fields


def replace(connection, *, student_id, previous_id, kind, document_id, form, actor, stamp):
    """Save the new record and scoped links in the Upload Review transaction."""
    source = require_source(connection, student_id, previous_id, kind)
    fields = reviewed_fields(source, kind, form)
    uploaded = connection.execute(
        """SELECT file_path FROM student_documents
            WHERE id=? AND student_id=? AND document_type=? AND is_active=1
              AND document_status='active' AND voided_at IS NULL""", (document_id, student_id, kind),
    ).fetchone()
    if not uploaded:
        raise ValueError("待确认附件与学生或文件类型不一致。")
    is_coe = "COE" in PARTS[kind]
    replacement = int(connection.execute(
        """INSERT INTO coe_oshc(student_id,application_cycle_id,document_kind,file_path,
                  school_name,coe_provider,coe_course,coe_course_level,student_name_on_coe,
                  coe_start_date,coe_end_date,coe_issued_date,caaw_welfare_start_date,
                  caaw_welfare_end_date,created_at)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (student_id, source["application_cycle_id"], kind, uploaded["file_path"],
         source["school_name"] or fields["coe_provider"], fields["coe_provider"],
         fields.get("coe_course"), source["coe_course_level"] if is_coe else None,
         source["student_name_on_coe"] if is_coe else None,
         fields.get("coe_start_date"), fields.get("coe_end_date"), fields.get("coe_issued_date"),
         fields.get("caaw_welfare_start_date"), fields.get("caaw_welfare_end_date"), stamp),
    ).lastrowid)
    connection.executemany(
        """INSERT INTO coe_document_deferrals(previous_id,replacement_id,document_role,confirmed_by,confirmed_at)
           VALUES(?,?,?,?,?)""",
        [(source["id"], replacement, role, actor, stamp) for role in PARTS[kind]],
    )
    if is_coe:
        connection.execute("UPDATE coe_oshc SET superseded_by_coe_id=? WHERE id=?", (replacement, source["id"]))
        _carry_course_links(connection, source, replacement, document_id, actor, stamp)
    return replacement


def _carry_course_links(connection, source, replacement, document_id, actor, stamp):
    connection.execute(
        """UPDATE revenue_enrolment_components SET coe_oshc_id=?
            WHERE coe_oshc_id=? AND status='active' AND commercial_case_id IN (
                SELECT id FROM revenue_commercial_cases WHERE student_id=? AND application_cycle_id=?)""",
        (replacement, source["id"], source["student_id"], source["application_cycle_id"]),
    )
    branches = [row[0] for row in connection.execute(
        """SELECT transfer_application_id FROM case_record_links
            WHERE record_type='coe' AND record_id=? AND validity_status='current'
              AND transfer_application_id IS NOT NULL""", (source["id"],),
    )]
    if branches:
        from student_lifecycle.transfer_v2_business_records import bind_authoritative_coe

        if len(branches) != 1:
            raise ValueError("原 CoE 关联了多个当前转学申请，请先核对。")
        bind_authoritative_coe(connection, student_id=source["student_id"], branch_id=branches[0],
                               coe_oshc_id=replacement, document_id=document_id,
                               actor_user_id=actor, occurred_at=stamp)
    link = connection.execute(
        "SELECT application_id,package_segment_id FROM higher_education_coe_links WHERE coe_oshc_id=?",
        (source["id"],),
    ).fetchone()
    if link:
        from higher_education_repository import HigherEducationRepository

        HigherEducationRepository(connection).link_coe(link[0], replacement, actor, stamp,
                                                        package_segment_id=link[1])


def visa_versions(connection, student_id, cycle_id):
    if not available(connection):
        return {}
    versions = {}
    for record_id, path, owner, kind, role, previous_id in connection.execute(
        """SELECT coe.id,coe.file_path,coe.application_cycle_id,coe.document_kind,v.document_role,v.previous_id
             FROM coe_document_deferrals v JOIN coe_oshc coe ON coe.id IN (v.previous_id,v.replacement_id)
            WHERE coe.student_id=?""", (student_id,),
    ):
        state = versions.setdefault(path, {"in_case": owner == cycle_id, "current": set(PARTS[kind]),
                                           "history": set(), "replacement": set()})
        if record_id == previous_id:
            state["current"].discard(role)
            state["history"].add(role)
        else:
            state["replacement"].add(role)
    return versions


def visa_file_is_current(versions, file_path, role=None):
    state = versions.get(file_path)
    if not state:
        return True
    return state["in_case"] and bool(state["current"] if role is None else role in state["current"])


def tuition_source_is_current(connection, component_uid, tuition_id):
    """Compare a structured tuition fact to evidence from the current CoE."""
    return connection.execute(
        """SELECT 1 FROM revenue_enrolment_components component
              JOIN revenue_tuition_facts tuition ON tuition.enrolment_component_id=component.id
              JOIN revenue_audit_events confirmation
                ON confirmation.aggregate_type='coe_intake_tuition'
               AND confirmation.action='student_intake_tuition_source_saved'
               AND confirmation.aggregate_uid=CAST(component.coe_oshc_id AS TEXT)
               AND json_extract(confirmation.after_json,'$.document_id')=tuition.evidence_document_id
             WHERE component.uid=? AND tuition.id=? AND tuition.status='active'""",
        (component_uid, tuition_id),
    ).fetchone() is not None


def commission_start(connection, coe_id):
    if coe_id is None or not available(connection):
        return None
    row = connection.execute(
        """SELECT coe.coe_start_date FROM coe_document_deferrals v JOIN coe_oshc coe ON coe.id=v.replacement_id
            WHERE v.replacement_id=? AND v.document_role='COE' AND coe.superseded_by_coe_id IS NULL""",
        (coe_id,),
    ).fetchone()
    return row[0] if row else None
