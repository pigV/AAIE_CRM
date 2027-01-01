"""Join actual school attendance to the existing Revenue case and course."""

from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from revenue.claim_eligibility import DOCUMENT_TYPE_ALIASES, _normalise_document_type
from revenue.operational_visibility import RevenueOperationalVisibility
from revenue.uploads import stage_revenue_upload


DOCUMENT_KIND = "school_actual_commencement_evidence"
ATTENDANCE_TYPES = DOCUMENT_TYPE_ALIASES["commencement_evidence"] | {
    "letterofconfirmation", "attendancecertificate", "certificateofattendance",
    "实际到校证明", "实际开学证明", "实际入学证明",
}
EXTENSIONS = {".pdf", ".png", ".jpg", ".jpeg"}


def _columns(connection, table):
    return {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}


def school_courses_for_confirmation(connection, case_id, *, tolerate_unavailable_coe=False):
    if not {"confirmed_at", "year_level_snapshot", "application_cycle_id"} <= _columns(
        connection, "student_school_enrolments"
    ) or not {"course_start_date"} <= _columns(connection, "offers") or not _columns(
        connection, "revenue_school_courses"
    ):
        return []
    courses = [dict(row) for row in connection.execute(
        """SELECT ec.id, ec.uid, ec.school_enrolment_id, ec.source_kind,
                  coe.id AS coe_id,
                  c.student_id, c.application_cycle_id, ac.cycle_type,
                  CASE WHEN ec.source_kind='coe_language' OR
                                 (course.school_id IS NOT NULL AND a.school_id IS NOT NULL
                                  AND course.school_id<>a.school_id) THEN NULL
                       ELSE coalesce(course.school_id, a.school_id, linked.school_id) END AS school_id,
                  coalesce(s.school_name, linked.school_name_snapshot) AS school_name,
                  coalesce(course.course_name, linked.course_name_snapshot,
                           CASE WHEN ec.source_kind='coe_language' THEN coe.letter_language_course_name
                                ELSE coe.letter_main_course_name END) AS course_name,
                  CASE WHEN ec.source_kind IN ('coe_language','school_language_course') THEN 'language'
                       ELSE 'main' END AS course_kind,
                  CASE WHEN ec.source_kind NOT IN ('coe_language','school_language_course')
                       THEN o.course_start_date END AS expected_date,
                  f.actual_commencement_date, proof.uid AS proof_uid
             FROM revenue_enrolment_components ec
             JOIN revenue_commercial_cases c ON c.id=ec.commercial_case_id
             JOIN application_cycles ac ON ac.id=c.application_cycle_id AND ac.student_id=c.student_id
             JOIN students st ON st.student_id=c.student_id AND st.deleted_at IS NULL
             LEFT JOIN cycle_final_acceptances a ON a.id=ec.final_acceptance_id
                AND a.application_cycle_id=ac.id AND a.student_id=c.student_id
                AND a.acceptance_status='active'
             LEFT JOIN offer_received_events oe ON oe.id=a.offer_received_event_id
                AND oe.application_cycle_id=ac.id AND oe.student_id=c.student_id AND oe.school_id=a.school_id
             LEFT JOIN offers o ON o.id=oe.legacy_offer_id
                AND o.student_id=c.student_id AND o.school_id=a.school_id
             LEFT JOIN revenue_school_courses course ON course.enrolment_component_id=ec.id
                AND course.commercial_case_id=c.id AND course.status='active'
             LEFT JOIN student_school_enrolments linked ON linked.id=ec.school_enrolment_id
                AND linked.student_id=c.student_id
             LEFT JOIN schools s ON s.id=coalesce(course.school_id,a.school_id,linked.school_id)
             LEFT JOIN coe_oshc coe ON coe.id=ec.coe_oshc_id AND coe.student_id=c.student_id
                AND coe.application_cycle_id=ac.id AND coe.superseded_by_coe_id IS NULL
             LEFT JOIN revenue_commencement_facts f ON f.enrolment_component_id=ec.id AND f.status='confirmed'
             LEFT JOIN revenue_documents proof ON proof.id=f.evidence_document_id
            WHERE c.id=? AND ec.status='active' AND ec.component_kind='school'
            ORDER BY ec.id""", (case_id,),
    )]

    for course in courses:
        try:
            coe = current_commencement_coe(connection, course)
        except OSError:
            if not tolerate_unavailable_coe:
                raise
            coe = None
            course["coe_unavailable"] = True
        course["coe_date"] = coe["coe_date"] if coe else None
        course["coe_document_id"] = coe["id"] if coe else None
    if courses:
        return courses

    # A confirmed CRM enrolment can exist without a Revenue course after a transfer.
    # Offer it for deliberate confirmation and create the link only on a valid submission.
    return [dict(row) for row in connection.execute(
        """SELECT 0 AS id,'' AS uid,e.id AS school_enrolment_id,'school_enrolment' AS source_kind,
                  c.student_id,c.application_cycle_id,ac.cycle_type,e.school_id,
                  e.school_name_snapshot AS school_name,e.course_name_snapshot AS course_name,
                  'main' AS course_kind,NULL AS expected_date,NULL AS coe_date,
                  NULL AS proof_uid,NULL AS actual_commencement_date,c.uid AS unlinked_case_uid
             FROM revenue_commercial_cases c
             JOIN application_cycles ac ON ac.id=c.application_cycle_id AND ac.student_id=c.student_id
             JOIN students st ON st.student_id=c.student_id AND st.deleted_at IS NULL
             JOIN student_school_enrolments e ON e.student_id=c.student_id AND e.application_cycle_id=ac.id
            WHERE c.id=? AND ac.education_stream='school_education'
              AND e.school_id IS NOT NULL AND e.enrolment_role='current' AND e.status='active'
              AND e.confirmed_by IS NOT NULL AND coalesce(e.confirmed_at,'')<>''
              AND coalesce(e.start_date,'')<>''
              AND NOT EXISTS(SELECT 1 FROM revenue_enrolment_components used
                 WHERE used.school_enrolment_id=e.id OR
                       (used.commercial_case_id=c.id AND used.component_kind='school'))""", (case_id,),
    )]


def current_commencement_coe(connection, course):
    if not course["coe_id"] or not course["school_id"]:
        return None
    from current_coe_evidence import read_course_evidence
    from final_school_coe import eligibility_reason
    from revenue.school_courses import school_coe_course_stage

    current = read_course_evidence(connection, student_id=course["student_id"],
                                   cycle_ids=(course["application_cycle_id"],)).current
    if course["coe_id"] not in current:
        return None
    row = connection.execute(
        """SELECT d.id,d.original_name,d.file_path,coe.coe_start_date,coe.coe_end_date,
                  coe.coe_provider,coe.school_name,coe.coe_course,coe.letter_language_start_date,
                  s.school_name AS school_name_snapshot,s.sector_key,s.state,d.id AS document_id
             FROM coe_oshc coe
             JOIN student_documents d ON d.student_id=coe.student_id AND d.file_path=coe.file_path
             JOIN schools s ON s.id=?
            WHERE coe.id=? AND upper(d.document_type) IN ('COE','COE_CAAW')
              AND d.is_active=1 AND d.document_status='active' AND d.voided_at IS NULL
            ORDER BY d.id DESC LIMIT 1""", (course["school_id"], course["coe_id"]),
    ).fetchone()
    if row is None or not Path(row["file_path"]).is_file():
        return None
    if course["course_kind"] == "language":
        if course["source_kind"] != "school_language_course" or school_coe_course_stage(row["coe_course"]) != "language":
            return None
        if not connection.execute(
            """SELECT 1 FROM revenue_school_courses sc
                 JOIN revenue_school_course_evidence ev ON ev.course_id=sc.id
                WHERE sc.enrolment_component_id=? AND sc.course_kind='language'
                  AND sc.school_id=? AND sc.status='active' AND ev.coe_oshc_id=?""",
            (course["id"], course["school_id"], course["coe_id"]),
        ).fetchone():
            return None
        start = row["letter_language_start_date"] or row["coe_start_date"]
        try:
            if date.fromisoformat(start) > date.fromisoformat(row["coe_end_date"]):
                return None
        except (ValueError, TypeError):
            return None
    else:
        if eligibility_reason(row, include_ended=True):
            return None
        start = row["coe_start_date"]
    return {**dict(row), "coe_date": start}


def can_confirm_coe(connection, actor_id):
    return connection.execute(
        "SELECT 1 FROM users WHERE id=? AND lower(username)='sonnyz' AND is_active=1 AND deleted_at IS NULL",
        (actor_id,),
    ).fetchone() is not None


def eligible_documents(connection, student_id):
    if not {"document_status", "voided_at"} <= _columns(connection, "student_documents"):
        return []
    return [dict(row) for row in connection.execute(
        """SELECT id,original_name,document_type,file_path FROM student_documents
            WHERE student_id=? AND is_active=1 AND document_status='active' AND voided_at IS NULL
            ORDER BY id DESC""", (student_id,),
    ) if _normalise_document_type(row["document_type"]) in ATTENDANCE_TYPES]


def matching_enrolments(connection, course):
    if not course["school_id"]:
        return []
    rows = connection.execute(
        """SELECT e.id,e.course_name_snapshot,e.year_level_snapshot,e.start_date,e.end_date
             FROM student_school_enrolments e
            WHERE e.student_id=? AND e.school_id=? AND e.status IN ('active','ended')
              AND e.enrolment_role<>'upcoming'
              AND e.confirmed_by IS NOT NULL AND coalesce(e.confirmed_at,'')<>''
              AND coalesce(e.start_date,'')<>''
              AND (e.application_cycle_id=? OR (e.application_cycle_id IS NULL AND
                   (e.id=? OR (e.lifecycle_context=? AND NOT EXISTS(
                       SELECT 1 FROM revenue_enrolment_components used
                        WHERE used.school_enrolment_id=e.id AND used.id<>? AND used.status='active')))))
              AND (? IS NULL OR e.id=?)
            ORDER BY e.id""",
        (course["student_id"], course["school_id"], course["application_cycle_id"],
         course["school_enrolment_id"], course["cycle_type"], course["id"],
         course["school_enrolment_id"], course["school_enrolment_id"]),
    )
    name = _normalise_document_type(course["course_name"])
    matches = []
    for row in rows:
        entry = dict(row)
        recorded = _normalise_document_type(entry["course_name_snapshot"])
        if name and recorded and name != recorded:
            continue
        if course["course_kind"] == "language" and (not name or name != recorded):
            continue
        matches.append(entry)
    return matches


def confirm_school_commencement(actions, component, form, *, case_uid=None):
    connection = actions.connection
    actual_date = date.fromisoformat(actions._required(form, "actual_commencement_date"))
    if actual_date > datetime.now(ZoneInfo("Australia/Melbourne")).date():
        raise ValueError("实际开学日期不能是未来日期。")
    enrolment_id = actions._optional_integer(form, "school_enrolment_id")
    student_document_id = actions._optional_integer(form, "student_document_id")
    coe_document_id = actions._optional_integer(form, "coe_document_id")
    if not enrolment_id or not (student_document_id or coe_document_id) or form.get("attendance_verified") != "1":
        raise ValueError("请选择学校入读记录和实际到校凭证，并确认凭证对应本课程。")

    with actions.repository.fee_write_transaction():
        if component is None:
            case = actions.repository.require_by_uid("revenue_commercial_cases", case_uid)
            case_id = case["id"]
        else:
            case_id = component["commercial_case_id"]
        visible = RevenueOperationalVisibility(connection).case_predicate("c")
        if not connection.execute(
            "SELECT 1 FROM revenue_commercial_cases c WHERE c.id=? AND " + visible,
            (case_id,),
        ).fetchone():
            raise PermissionError("该财务档案当前不可操作。")
        courses = school_courses_for_confirmation(connection, case_id)
        if component is None:
            course = next((item for item in courses if item["school_enrolment_id"] == enrolment_id
                           and (item.get("unlinked_case_uid") or item["source_kind"] == "school_enrolment")), None)
        else:
            course = next((item for item in courses if item["id"] == component["id"]), None)
        enrolment = next((row for row in matching_enrolments(connection, course)
                          if row["id"] == enrolment_id), None) if course else None
        if enrolment is None:
            raise ValueError("学校、申请周期、课程或年级与已确认的入读记录不一致，请先核对。")
        day = actual_date.isoformat()
        if day < enrolment["start_date"] or (enrolment["end_date"] and day > enrolment["end_date"]):
            raise ValueError("实际开学日期超出已确认的入读日期范围，请先核对。")
        expected_grade = str(enrolment["year_level_snapshot"] or "")
        if form.get(f"grade_{enrolment_id}", "") != expected_grade:
            raise ValueError("入读年级已变化，请刷新页面后重新核对。")
        if student_document_id:
            document = next((doc for doc in eligible_documents(connection, course["student_id"])
                             if doc["id"] == student_document_id), None)
        else:
            if not can_confirm_coe(connection, actions.actor_user_id):
                raise PermissionError("CoE 入学日期须由指定账号确认。")
            document = current_commencement_coe(connection, course) if course.get("coe_id") else None
            if document is None or document["id"] != coe_document_id or document["coe_date"] != day:
                raise ValueError("当前 CoE 或课程开始日已变化，请刷新并核对；如实际日期不同，请提供到校凭证。")
            student_document_id = coe_document_id
        if document is None:
            raise ValueError("凭证不属于该学生，或文件类型不适合作为实际到校证明。")
        path = Path(document["file_path"])
        try:
            with path.open("rb") as source:
                content = source.read(20 * 1024 * 1024 + 1)
        except OSError as error:
            raise ValueError("学生档案中的实际到校凭证目前无法读取。") from error
        if component is None:
            if course.get("unlinked_case_uid"):
                component = actions.service.link_enrolment_component(
                    case_uid, "school", "school_enrolment", enrolment_id, actions.actor_user_id,
                    f"school-commencement-enrolment:{case_id}:{enrolment_id}", school_enrolment_id=enrolment_id,
                )
            else:
                component = actions.repository.require_by_uid("revenue_enrolment_components", course["uid"])
        staged = stage_revenue_upload(
            actions.document_root / "school-commencement" / str(component["id"]) / str(student_document_id),
            SimpleNamespace(filename=Path(document["original_name"]).name, data=content),
            EXTENSIONS,
        )
        key = f"school-commencement:{component['id']}:{enrolment_id}:{student_document_id}:{staged.sha256}"
        proof = actions.service.register_document(
            DOCUMENT_KIND, str(staged.path), staged.sha256, staged.mime_type,
            staged.size_bytes, "imported", actions.actor_user_id, key + ":document",
        )
        connection.execute(
            """UPDATE revenue_enrolment_components SET school_enrolment_id=?
                WHERE id=? AND school_enrolment_id IS NULL""", (enrolment_id, component["id"]),
        )
        current = connection.execute(
            """SELECT * FROM revenue_commencement_facts
                WHERE enrolment_component_id=? AND status='confirmed'""", (component["id"],),
        ).fetchone()
        if current and current["actual_commencement_date"] == day and current["evidence_document_id"] == proof["id"]:
            return {"commencement_status": "confirmed", "commencement": dict(current)}
        fact = actions.service.confirm_commencement(
            component["uid"], day, actions.actor_user_id,
            f"{key}:{day}:after:{current['id'] if current else 0}", proof["id"],
        )
        return {"commencement_status": "confirmed", "commencement": fact}


def can_read_school_evidence(connection, document_id):
    visible = RevenueOperationalVisibility(connection).case_predicate("c")
    return connection.execute(
        """SELECT 1 FROM revenue_commencement_facts f
             JOIN revenue_enrolment_components ec ON ec.id=f.enrolment_component_id
             JOIN revenue_commercial_cases c ON c.id=ec.commercial_case_id
            WHERE f.evidence_document_id=? AND """ + visible, (document_id,),
    ).fetchone() is not None
