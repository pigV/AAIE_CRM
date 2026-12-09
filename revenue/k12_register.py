"""Read the confirmed school enrolment history and pending applications."""
from collections import defaultdict
from datetime import date

from revenue.operational_visibility import RevenueOperationalVisibility


def _date(value):
    try:
        return date.fromisoformat(value) if value else None
    except ValueError:
        return None


def read_register(connection, school_id, *, today, start=None, end=None):
    """Count students once per school, retaining all matching enrolment periods."""
    if start and end and start > end:
        raise ValueError("开始日期不能晚于结束日期。")

    visible = RevenueOperationalVisibility(connection).student_predicate("s")
    registered = defaultdict(list)
    registered_ids = set()
    undated = set()
    for sid, status, role, raw_start, raw_end, grade in connection.execute(
        f"""SELECT e.student_id,e.status,e.enrolment_role,e.start_date,e.end_date,e.year_level_snapshot
              FROM student_school_enrolments e JOIN students s ON s.student_id=e.student_id
             WHERE e.school_id=?
               AND ((e.status='active' AND e.enrolment_role='current') OR e.status='ended')
               AND {visible}
             ORDER BY e.student_id,e.start_date,e.id""", (school_id,),
    ):
        registered_ids.add(sid)
        began = _date(raw_start)
        finished = _date(raw_end) if raw_end else today if status == "active" else None
        if not began or not finished or began > finished:
            undated.add(sid)
            if start or end:
                continue
        elif (start and finished < start) or (end and began > end):
            continue
        registered[sid].append({"status": status, "role": role, "start": raw_start,
                                "end": raw_end, "year_level": grade})

    unregistered = defaultdict(list)
    for sid, source, status, raw_day in connection.execute(
        f"""WITH records AS (
                SELECT student_id,'申请' AS source,status,submitted_at AS event_date
                  FROM private_school_applications WHERE school_id=? AND submitted_at IS NOT NULL
                UNION
                SELECT a.student_id,'申请',p.application_status,a.submitted_at
                  FROM public_application_preferences p
                  JOIN public_application_groups a ON a.id=p.public_application_group_id
                 WHERE p.school_id=? AND a.submitted_at IS NOT NULL
                UNION
                SELECT student_id,'Offer','',received_at FROM offer_received_events
                 WHERE school_id=? AND source_kind IN ('public','private')
             )
             SELECT r.student_id,r.source,r.status,r.event_date
               FROM records r JOIN students s ON s.student_id=r.student_id
              WHERE {visible} ORDER BY r.student_id,r.event_date
          """,
        (school_id, school_id, school_id),
    ):
        day = _date(raw_day[:10]) if raw_day else None
        if sid in registered_ids or (start and (not day or day < start)) or (end and (not day or day > end)):
            continue
        unregistered[sid].append({"source": source, "status": status, "date": day.isoformat() if day else ""})

    return {"registered": dict(registered), "unregistered": dict(unregistered), "undated": len(undated)}


def read_annual_register(connection, school_id, *, year, today):
    from revenue.k12_tuition import resolve_annual_tuition

    register = read_register(connection, school_id, today=today,
                             start=date(year, 1, 1), end=date(year, 12, 31))
    tuition_by_grade = {}
    for periods in register["registered"].values():
        for period in periods:
            began = _date(period["start"])
            if not began or began.year != year:
                period["tuition"] = {"status": "grade_required"}
                continue
            grade = period["year_level"]
            if grade not in tuition_by_grade:
                tuition_by_grade[grade] = resolve_annual_tuition(connection, school_id, year, grade)
            period["tuition"] = tuition_by_grade[grade]
    return register
