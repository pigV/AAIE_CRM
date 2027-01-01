"""Derive student planning dates without advancing the original student records."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, time
import json
import re
from urllib.parse import urlencode

from current_coe_evidence import current_replacement_id, read_course_evidence
from dashboard_business_time import MELBOURNE_TIMEZONE, business_date_iso
from reminder_center import canonical_dedupe_key, create_from_event


KINDS = {
    "year7": "Year 7 中学申请",
    "foundation": "Foundation 预科申请",
    "bachelor": "Bachelor 本科申请",
    "master": "Master 硕士申请",
    "visa": "学生签证到期",
}
FOLLOWUP_STATUSES = {
    "pending": "待跟进",
    "contacted": "已联系学生或家长",
    "started": "已启动申请",
    "completed": "已完成",
    "deferred": "暂缓",
}
GRADE_TARGETS = {6: "year7", 11: "foundation", 12: "bachelor"}


@dataclass(frozen=True)
class Plan:
    student_id: str
    kind: str
    key: str
    target: date
    remind_on: date
    source: str
    visa_type: str = ""


def available(connection):
    return connection.execute(
        "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='student_planning_followups'"
    ).fetchone() is not None


def today_in_melbourne():
    return datetime.now(MELBOURNE_TIMEZONE).date()


def as_date(value):
    parsed = business_date_iso(value)
    result = date.fromisoformat(parsed) if parsed else None
    return result if result and result.year >= 1901 else None


def prior_year(value):
    try:
        return value.replace(year=value.year - 1)
    except ValueError:
        return value.replace(year=value.year - 1, day=28)


def grade_number(value):
    value = str(value or "").strip().lower()
    if value in {"prep", "foundation", "reception", "kindergarten"}:
        return 0
    matched = re.fullmatch(r"(?:year\s*)?(1[0-2]|[1-9])", value)
    return int(matched[1]) if matched else None


def grade_label(value):
    return "Prep" if value == 0 else f"Year {value}"


def _open_students(connection, student_id):
    return connection.execute(
        """SELECT s.student_id,s.passport_first_name,s.passport_last_name,s.consultant_id,
                  s.current_year_level,s.applying_year_level,s.application_stream,p.grade_year,p.grade_level,
                  p.bachelor_end_date,
                  CASE WHEN json_valid(s.form_data_json)
                       THEN json_extract(s.form_data_json,'$.current_school_name') END AS profile_school
             FROM students s LEFT JOIN student_planning_profiles p USING(student_id)
            WHERE s.deleted_at IS NULL AND (? IS NULL OR s.student_id=?)
            ORDER BY s.passport_last_name,s.passport_first_name,s.student_id""",
        (student_id, student_id),
    )


def _first_by_student(rows):
    result = {}
    for row in rows:
        result.setdefault(str(row["student_id"]), dict(row))
    return result


def _enrolments(connection, student_id=None):
    return _first_by_student(connection.execute(
        """SELECT student_id, school_name_snapshot, course_name_snapshot,
                  year_level_snapshot, start_date, end_date
             FROM student_school_enrolments
            WHERE enrolment_role='current' AND status='active'
              AND (? IS NULL OR student_id=?)
            ORDER BY student_id, COALESCE(start_date,'') DESC,id DESC""",
        (student_id, student_id),
    ))


def _course_documents(connection, student_id):
    rows = list(connection.execute(
        """SELECT coe.id,coe.student_id,coe.coe_course,coe.coe_course_level,
                  coe.coe_start_date,coe.coe_end_date,coe.coe_provider,coe.school_name,
                  cycle.id AS cycle_id,cycle.education_stream
             FROM coe_oshc coe JOIN application_cycles cycle
               ON cycle.id=coe.application_cycle_id AND cycle.student_id=coe.student_id
            WHERE upper(coe.document_kind) IN ('COE','COE_CAAW')
              AND COALESCE(cycle.outcome,'') NOT IN
                  ('withdrawn','cancelled','canceled','superseded_by_transfer')
              AND (? IS NULL OR coe.student_id=?)""",
        (student_id, student_id),
    ))
    evidence = read_course_evidence(
        connection, student_id=student_id,
        cycle_ids=tuple({row["cycle_id"] for row in rows}) if student_id is None else (),
        include_linked_higher_education=True,
    )
    return {row["id"]: row for row in rows if row["id"] in evidence.current}, evidence


def _bachelor_courses(connection, documents, evidence, student_id=None):
    candidates = defaultdict(list)
    for row in connection.execute(
        """SELECT ac.student_id,a.id,COALESCE(NULLIF(s.course_name,''),a.course_name) AS course_name,
                  a.status,s.id AS segment_id,l.coe_oshc_id,ac.id AS cycle_id,
                  EXISTS(SELECT 1 FROM higher_education_offers o
                      WHERE o.application_id=a.id AND
                            (s.id IS NULL OR o.package_segment_id=s.id)
                        AND lower(o.status) IN ('received','accepted','offered')) AS has_offer
             FROM higher_education_applications a
             JOIN application_cycles ac ON ac.id=a.application_cycle_id
             LEFT JOIN higher_education_package_segments s ON s.application_id=a.id
             LEFT JOIN higher_education_coe_links l ON l.application_id=a.id
                  AND l.package_segment_id IS s.id
            WHERE a.is_current=1
              AND COALESCE(ac.outcome,'') NOT IN ('withdrawn','cancelled','canceled','superseded_by_transfer')
              AND lower(a.status) NOT IN ('withdrawn','cancelled','canceled','rejected','refused','declined')
              AND lower(COALESCE(s.course_type,a.course_type))='bachelor'
              AND (? IS NULL OR ac.student_id=?)""",
        (student_id, student_id),
    ):
        current_id = current_replacement_id(evidence, row["coe_oshc_id"])
        coe = documents.get(current_id)
        end = None
        if coe and coe["student_id"] == row["student_id"] and coe["cycle_id"] == row["cycle_id"]:
            end = as_date(coe["coe_end_date"])
        if end or row["has_offer"] or row["status"].lower() in {"accepted", "enrolled", "commenced", "offer_received", "offered"}:
            candidates[row["student_id"]].append(
                (end, f'he-{row["id"]}-{row["segment_id"] or 0}', row["course_name"])
            )
    canonical_with_dates = {
        sid for sid, rows in candidates.items() if any(end for end, _, _ in rows)
    }
    for row in documents.values():
        if row["education_stream"] != "higher_education" or row["student_id"] in canonical_with_dates:
            continue
        degree = str(row["coe_course_level"] or "").strip() or str(row["coe_course"] or "").strip()
        if not re.match(r"bachelor\b", degree, re.I):
            continue
        candidates[row["student_id"]].append(
            (as_date(row["coe_end_date"]), f'coe-{row["id"]}', row["coe_course"])
        )
    return {
        sid: max(rows, key=lambda item: (item[0] or date.min, item[1]))
        for sid, rows in candidates.items()
    }


def _current_courses(documents, today):
    matches = defaultdict(dict)
    for row in documents.values():
        start, end = as_date(row["coe_start_date"]), as_date(row["coe_end_date"])
        course = str(row["coe_course"] or "").strip()
        school = str(row["coe_provider"] or "").strip() or str(row["school_name"] or "").strip()
        if not (start and end and start <= today <= end and course and school):
            continue
        identity = tuple(" ".join(value.casefold().split()) for value in (school, course))
        matches[row["student_id"]][identity] = (school, course)
    return {sid: tuple(options.values()) for sid, options in matches.items()}


def _current_school_and_course(enrolment, candidates):
    school = str(enrolment.get("school_name_snapshot") or "").strip()
    course = str(enrolment.get("course_name_snapshot") or "").strip()
    if course:
        return school, course
    if school:
        school_key = " ".join(school.casefold().split())
        candidates = tuple(pair for pair in candidates if " ".join(pair[0].casefold().split()) == school_key)
    if len(candidates) == 1:
        return candidates[0]
    return school, ""


def _student_visa_type(label):
    return not re.search(r"\b(590|600)\b|guardian|visitor|陪读|父亲|母亲|mother|father", label, re.I)


def _visas(connection):
    candidates = defaultdict(list)
    for row in connection.execute(
        """SELECT vc.student_id,vc.id,vc.visa_subclass,vc.case_type,vc.visa_type,
                  vc.relationship_to_student,vc.expiry_date,vc.visa_expiry_date,
                  vc.result_date,vc.grant_date,vc.school_name
             FROM visa_cases vc
             LEFT JOIN visa_result_status_current vr ON vr.visa_case_id=vc.id
            WHERE vc.archived_at IS NULL AND
               lower(COALESCE(NULLIF(vr.effective_result,''),NULLIF(vc.result_status,''),
                              NULLIF(vc.decision_status,''),vc.visa_status,'')) IN ('granted','active')"""
    ):
        label = " ".join(str(row[key] or "") for key in
                         ("visa_subclass","case_type","visa_type","relationship_to_student"))
        expires = as_date(row["expiry_date"]) or as_date(row["visa_expiry_date"])
        if expires and _student_visa_type(label):
            candidates[row["student_id"]].append((
                as_date(row["grant_date"]) or as_date(row["result_date"]),
                expires, 1, row["id"], row["visa_subclass"] or row["case_type"] or row["visa_type"], row["school_name"],
            ))
    for row in connection.execute(
        """SELECT id,student_id,visa_type,visa_grant_date,visa_expiry_date FROM visas
            WHERE lower(trim(visa_status)) IN ('granted','active')"""
    ):
        expires = as_date(row["visa_expiry_date"])
        if expires and _student_visa_type(str(row["visa_type"] or "")):
            candidates[row["student_id"]].append((
                as_date(row["visa_grant_date"]), expires, 0, row["id"], row["visa_type"], None,
            ))

    result = {}
    for sid, options in candidates.items():
        newest = max(options, key=lambda item: (item[0] or date.min, item[2], item[1], item[3]))
        # A legacy row from the same grant must not outlive its corrected case record.
        result[sid] = newest
    return result


def grade_snapshot(student, enrolment, today):
    year, level = student["grade_year"], student["grade_level"]
    start = as_date(enrolment.get("start_date"))
    if year is None and start:
        level = grade_number(enrolment.get("year_level_snapshot"))
        if level is not None:
            year = start.year
    if year is None or year > today.year:
        return year, level, None
    return year, level, level + today.year - year


def current_grade_for_student(connection, student_id, today):
    if not available(connection):
        return None
    student = _open_students(connection, student_id).fetchone()
    if student is None:
        return None
    enrolment = _enrolments(connection, student_id).get(student_id, {})
    return _display_grade(student, enrolment, today)


def _display_grade(student, enrolment, today):
    _, _, grade = grade_snapshot(student, enrolment, today)
    if grade is None:
        return None
    return grade_label(grade) if grade <= 12 else "已超出中小学年级"


def grade_filter_values(connection, today):
    if not available(connection):
        return {
            row["student_id"]: (row["current_year_level"], row["applying_year_level"])
            for row in connection.execute(
                "SELECT student_id,current_year_level,applying_year_level FROM students WHERE deleted_at IS NULL"
            )
        }
    enrolments = _enrolments(connection)
    return {
        row["student_id"]: (
            _display_grade(row, enrolments.get(row["student_id"], {}), today) or row["current_year_level"],
            row["applying_year_level"],
        )
        for row in _open_students(connection, None)
    }


def load_students(connection, today, student_id=None):
    enrolments = _enrolments(connection, student_id)
    documents, evidence = _course_documents(connection, student_id)
    bachelors = _bachelor_courses(connection, documents, evidence, student_id)
    current_courses = _current_courses(documents, today)
    visas = _visas(connection)
    result = {}
    for row in _open_students(connection, student_id):
        student = dict(row)
        sid = student["student_id"]
        enrolment = enrolments.get(sid, {})
        anchor_year, level, advanced = grade_snapshot(student, enrolment, today)
        current = grade_label(advanced) if advanced is not None and advanced <= 12 else None

        plans = {}
        if advanced in GRADE_TARGETS:
            kind = GRADE_TARGETS[advanced]
            target = date(today.year + 1, 1, 1)
            plans[kind] = Plan(sid, kind, f"{kind}-{target.year}", target, prior_year(target), "在读年级")
        completion, bachelor_key, bachelor_course = bachelors.get(sid, (None, "profile", None))
        manual_end = as_date(student["bachelor_end_date"])
        if manual_end or completion:
            target = manual_end or completion
            plans["master"] = Plan(sid, "master", f"master-{bachelor_key}", target, prior_year(target),
                                   "登记的本科毕业日" if manual_end else "本科 CoE 课程结束")
        visa = visas.get(sid)
        if visa:
            _, expires, from_case, visa_id, visa_type, visa_school = visa
            source = "签证案件" if from_case else "签证档案"
            plans["visa"] = Plan(sid, "visa", f"visa-{from_case}-{visa_id}", expires,
                                 prior_year(expires), source, visa_type or "待补资料")
        missing = []
        if anchor_year is None and (grade_number(student["current_year_level"]) is not None
                                   or student["application_stream"] == "school_education"):
            missing.append("登记年份及年级")
        if sid in bachelors and "master" not in plans:
            missing.append("本科预计毕业日")
        if "visa" not in plans:
            missing.append("学生签证到期日")
        enrolled_from = as_date(enrolment.get("start_date"))
        enrolled_until = as_date(enrolment.get("end_date"))
        current_enrolment = enrolment
        if (enrolled_from and enrolled_from > today) or (enrolled_until and enrolled_until < today):
            current_enrolment = {}
        school, course = _current_school_and_course(
            current_enrolment, current_courses.get(sid, ()),
        )
        if not course:
            school = school or (visa[5] if visa else None) or student["profile_school"]
        student.update(
            plans=plans, missing=missing, current_grade=current, grade_anchor_year=anchor_year,
            grade_anchor_level=level,
            school=school, course=course, bachelor_course=bachelor_course,
        )
        result[sid] = student
    return result


def load_followups(connection, student_id=None):
    return {(row["student_id"], row["plan_key"]): dict(row)
            for row in connection.execute(
                "SELECT * FROM student_planning_followups WHERE ? IS NULL OR student_id=?",
                (student_id, student_id),
            )}


def active_users(connection):
    return {row["id"]: row["display_name"] for row in connection.execute(
        "SELECT id,display_name FROM users WHERE is_active=1 AND deleted_at IS NULL ORDER BY display_name,id"
    )}


def default_assignee(connection):
    row = connection.execute(
        """SELECT u.id FROM users u JOIN roles r ON r.id=u.role_id
            WHERE r.name='Admin' AND u.is_active=1 AND u.deleted_at IS NULL
            ORDER BY (u.username='admin') DESC,u.id LIMIT 1"""
    ).fetchone()
    return row[0] if row else None


def assignment(student, followup, users, default_owner):
    owner = followup.get("owner_id") or student["consultant_id"] or default_owner
    if owner not in users:
        owner = default_owner
    return owner, users.get(owner, "")


def _event(connection, sid, key, payload, actor, now):
    connection.execute(
        """INSERT INTO student_planning_history(student_id,plan_key,event_json,actor_id,occurred_at)
           VALUES(?,?,?,?,?)""",
        (sid, key, json.dumps(payload, ensure_ascii=False), actor, now),
    )


def save_profile(connection, student, form, actor, now):
    year, level, raw_end = (str(form.get(name, "")).strip()
                            for name in ("grade_year", "grade_level", "bachelor_end_date"))
    if bool(year) != bool(level) or (year and not re.fullmatch(r"[0-9]{4}", year)):
        raise ValueError("请同时填写有效的登记年份和年级。")
    grade_year, grade_level = (int(year), grade_number(level) if level != "0" else 0) if year else (None, None)
    if grade_year is not None and (not 1900 <= grade_year <= today_in_melbourne().year or grade_level is None):
        raise ValueError("登记年份或年级无效。")
    end = date.fromisoformat(raw_end).isoformat() if raw_end else None
    if end and not as_date(end):
        raise ValueError("本科预计毕业日期无效。")
    previous = (student["grade_year"], student["grade_level"], student["bachelor_end_date"])
    current = (grade_year, grade_level, end)
    if previous == current:
        return
    sid = student["student_id"]
    connection.execute(
        """INSERT INTO student_planning_profiles VALUES(?,?,?,?,?,?)
           ON CONFLICT(student_id) DO UPDATE SET grade_year=excluded.grade_year,
              grade_level=excluded.grade_level,bachelor_end_date=excluded.bachelor_end_date,
              updated_by=excluded.updated_by,updated_at=excluded.updated_at""",
        (sid, *current, actor, now),
    )
    _event(connection, sid, "profile", {"before": previous, "after": current}, actor, now)


def save_followup(connection, plan, form, actor, now):
    status = str(form.get("status", ""))
    notes = str(form.get("notes", "")).strip()
    owner = int(form["owner_id"]) if form.get("owner_id") else None
    if status not in FOLLOWUP_STATUSES or len(notes) > 2000:
        raise ValueError("无效的跟进状态或备注过长。")
    if owner is not None and owner not in active_users(connection):
        raise ValueError("请选择有效的负责人。")
    if form.get("target_date") != plan.target.isoformat():
        raise ValueError("计划日期已变化，请重新打开并核对。")
    previous = connection.execute(
        "SELECT * FROM student_planning_followups WHERE student_id=? AND plan_key=?",
        (plan.student_id, plan.key),
    ).fetchone()
    if int(form.get("revision", -1)) != (previous["revision"] if previous else 0):
        raise ValueError("跟进记录已更新，请重新打开并核对。")
    custom = str(form.get("reminder_date", "")).strip()
    reminder_date = date.fromisoformat(custom).isoformat() if custom else None
    current = {"target_date": plan.target.isoformat(), "status": status, "owner_id": owner,
               "reminder_date": reminder_date, "notes": notes}
    if previous and all(previous[key] == value for key, value in current.items()):
        return
    connection.execute(
        """INSERT INTO student_planning_followups
              (student_id,plan_key,target_date,status,owner_id,reminder_date,notes,updated_at)
           VALUES(?,?,?,?,?,?,?,?)
           ON CONFLICT(student_id,plan_key) DO UPDATE SET
              target_date=excluded.target_date,status=excluded.status,owner_id=excluded.owner_id,
              reminder_date=excluded.reminder_date,notes=excluded.notes,
              revision=student_planning_followups.revision+1,updated_at=excluded.updated_at""",
        (plan.student_id, plan.key, *current.values(), now),
    )
    _event(connection, plan.student_id, plan.key, current, actor, now)


def scheduled_date(plan, followup):
    if followup.get("target_date") == plan.target.isoformat() and followup.get("reminder_date"):
        return date.fromisoformat(followup["reminder_date"])
    return plan.remind_on


def sync_reminders(database, connection, today, now, default_owner, *, student_id=None):
    if not available(connection):
        return 0
    students = load_students(connection, today, student_id)
    followups = load_followups(connection, student_id)
    users = active_users(connection)
    existing = {
        row["dedupe_key"]: row for row in connection.execute(
            """SELECT * FROM reminders WHERE source_module='student_planning'
                 AND (? IS NULL OR student_id=?)""", (student_id, student_id),
        )
    }
    generated = 0
    wanted = set()
    for student in students.values():
        sid = student["student_id"]
        for plan in student["plans"].values():
            followup = followups.get((sid, plan.key), {})
            remind = scheduled_date(plan, followup)
            owner_id, owner_name = assignment(student, followup, users, default_owner)
            if not owner_id or followup.get("status") in {"completed", "deferred"}:
                continue
            key = canonical_dedupe_key("student_planning", sid, plan.key)
            wanted.add(key)
            old = existing.get(key)
            if not old and remind > today and not followup.get("reminder_date"):
                continue
            due_dt = datetime.combine(plan.target, time(17), MELBOURNE_TIMEZONE).isoformat()
            notify_dt = datetime.combine(remind, time(9), MELBOURNE_TIMEZONE).isoformat()
            description = f"计划日期 {plan.target:%d/%m/%Y}，请联系学生及家长跟进。"
            if old:
                if (old["due_datetime"],old["reminder_datetime"],old["assigned_to_user_id"],
                    old["assigned_to_name"],old["status"]) == (due_dt,notify_dt,owner_id,owner_name,"Pending"):
                    continue
                changed = old["reminder_datetime"] != notify_dt or old["due_datetime"] != due_dt
                cancelled_by_planning = old["status"] == "Cancelled" and old["metadata_json"] == '{"planning_paused":true}'
                if cancelled_by_planning or changed:
                    connection.execute(
                        """UPDATE reminders SET status='Pending',snooze_until=NULL,completed_at=NULL,
                               completed_by=NULL,dismissed_at=NULL,dismissed_by=NULL,metadata_json='{}' WHERE id=?""",
                        (old["id"],),
                    )
                if changed:
                    _event(connection, sid, plan.key, {
                        "schedule_changed": plan.target.isoformat(), "reminder_date": remind.isoformat(),
                    }, None, now)
                if changed or cancelled_by_planning or old["assigned_to_user_id"] != owner_id or old["assigned_to_name"] != owner_name:
                    connection.execute(
                        """UPDATE reminders SET due_date=?,due_datetime=?,reminder_datetime=?,
                               assigned_to_user_id=?,assigned_to_name=?,description=?,updated_at=? WHERE id=?""",
                        (plan.target.isoformat(),due_dt,notify_dt,owner_id,owner_name,description,now,old["id"]),
                    )
                continue
            result = create_from_event(database, {
                "dedupe_key": key, "student_id": sid, "reminder_type": f"planning_{plan.kind}",
                "title": KINDS[plan.kind], "description": description,
                "related_module": "student_planning", "related_record_id": sid,
                "assigned_to_user_id": owner_id, "assigned_to_name": owner_name,
                "due_date": plan.target.isoformat(), "due_datetime": due_dt, "reminder_datetime": notify_dt,
                "source_type": "student_planning", "source_record_id": key, "source_module": "student_planning",
                "source_object_type": "student", "source_object_id": sid, "source_event_type": plan.kind,
                "source_event_id": plan.key, "created_at": now, "auto_generated": True,
                "suggested_action": "/reminders/student-planning?" + urlencode({"kind":plan.kind,"student":sid}),
            }, connection=connection)
            generated += int(result["_created"])
    for key, row in existing.items():
        if key not in wanted and row["status"] not in {"Completed","Dismissed","Cancelled"}:
            connection.execute(
                """UPDATE reminders SET status='Cancelled',snooze_until=NULL,updated_at=?,
                       metadata_json='{"planning_paused":true}' WHERE id=?""",
                (now,row["id"]),
            )
    return generated
