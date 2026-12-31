"""Current and historical CoE evidence for an exact final school acceptance."""

from datetime import date, datetime
import json
import re
from zoneinfo import ZoneInfo
from business_changes.coe import synchronized_coe_confirmation


def school_coe_rows(conn, cycle_ids):
    if not cycle_ids:
        return []
    marks = ",".join("?" for _ in cycle_ids)
    cursor = conn.execute(f"""
        SELECT acceptance.id AS acceptance_id, acceptance.application_cycle_id,
               acceptance.offer_received_event_id AS offer_event_id,
               acceptance.student_id, acceptance.school_name_snapshot, school.id AS school_id,
               school.sector_key, school.state,
               coe.id AS coe_id, coe.coe_provider, coe.school_name, coe.coe_course,
               coe.coe_start_date, coe.coe_end_date, coe.file_path,
               document.id AS document_id, confirmation.evidence_snapshot
          FROM cycle_final_acceptances AS acceptance
          JOIN application_cycles AS cycle ON cycle.id=acceptance.application_cycle_id
               AND cycle.student_id=acceptance.student_id
          LEFT JOIN offer_received_events AS original_offer
            ON acceptance.school_id IS NULL
               AND original_offer.id=acceptance.offer_received_event_id
               AND original_offer.application_cycle_id=acceptance.application_cycle_id
               AND original_offer.student_id=acceptance.student_id
               AND original_offer.school_name_snapshot=acceptance.school_name_snapshot
          LEFT JOIN schools AS school
            ON school.id=coalesce(acceptance.school_id,original_offer.school_id)
          JOIN coe_oshc AS coe ON coe.application_cycle_id=cycle.id
               AND coe.student_id=cycle.student_id
          LEFT JOIN student_documents AS document ON document.id=(
               SELECT max(d.id) FROM student_documents d
                WHERE d.student_id=coe.student_id AND d.file_path=coe.file_path
                  AND d.is_active=1 AND d.document_status='active' AND d.voided_at IS NULL
          )
          LEFT JOIN final_school_coe_confirmations AS confirmation
               ON confirmation.final_acceptance_id=acceptance.id AND confirmation.coe_id=coe.id
         WHERE cycle.id IN ({marks}) AND cycle.cycle_type='initial'
           AND cycle.education_stream='school_education' AND cycle.status='active'
           AND acceptance.acceptance_status='active'
           AND upper(coe.document_kind) IN ('COE','COE_CAAW')
    """, tuple(cycle_ids))
    keys = [column[0] for column in cursor.description]
    return [dict(zip(keys, row)) for row in cursor]



def current_school_coe_rows(conn, cycle_ids, *, include_ended=False):
    """Return the saved main-course uploads eligible for their final acceptance."""
    from current_coe_evidence import read_course_evidence

    current = read_course_evidence(conn, cycle_ids=cycle_ids).current
    if not current:
        return []
    return [row for row in school_coe_rows(conn, cycle_ids)
            if row["coe_id"] in current and not eligibility_reason(row, include_ended=include_ended)]


def current_school_coe_upload_cycles(conn, cycle_ids, *, today):
    """Find exactly owned current uploads that may still need a school/course review."""
    if not cycle_ids:
        return set()
    from current_coe_evidence import read_course_evidence
    from dashboard_business_time import business_date_iso

    current = read_course_evidence(conn, cycle_ids=cycle_ids).current
    if not current:
        return set()
    marks = ",".join("?" for _ in cycle_ids)
    return {
        cycle_id for coe_id, cycle_id, end_date in conn.execute(f"""
            SELECT coe.id,cycle.id,coe.coe_end_date
              FROM coe_oshc coe JOIN application_cycles cycle
                ON cycle.id=coe.application_cycle_id AND cycle.student_id=coe.student_id
             WHERE cycle.id IN ({marks}) AND cycle.status='active'
               AND cycle.cycle_type='initial' AND cycle.education_stream='school_education'
        """, tuple(cycle_ids))
        if coe_id in current and (business_date_iso(end_date) or today) >= today
    }


def evidence_snapshot(row):
    return json.dumps([row[key] for key in (
        "school_name_snapshot", "sector_key", "state", "coe_provider", "school_name", "coe_course",
        "coe_start_date", "coe_end_date", "file_path", "document_id",
    )], ensure_ascii=False)


def course_document_issue(row, today=None, *, include_ended=False):
    today = today or datetime.now(ZoneInfo("Australia/Melbourne")).date()
    if not row["document_id"] or not row["file_path"]:
        return "缺少有效 CoE 附件"
    try:
        start = date.fromisoformat(row["coe_start_date"] or "")
        end = date.fromisoformat(row["coe_end_date"] or "")
    except ValueError:
        return "CoE 课程日期待核对"
    if end < start or (not include_ended and end < today):
        return "CoE 课程已结束或日期有误"
    if not (row["coe_course"] or "").strip() or not (row["coe_provider"] or row["school_name"] or "").strip():
        return "CoE 提供方或课程待核对"
    return ""


def eligibility_reason(row, today=None, *, include_ended=False):
    from revenue.school_courses import school_coe_course_stage

    issue = course_document_issue(row, today, include_ended=include_ended)
    if issue:
        return issue
    course = row["coe_course"] or ""
    if school_coe_course_stage(course) == "language" or re.search(
        r"\b(foundation|pathway|preparatory|preparation|bridging)\b|预科|衔接", course, re.I,
    ):
        return "这份 CoE 属于语言或衔接课程，请核对主课 CoE"
    school_name = row["school_name_snapshot"]
    provider = row["coe_provider"] or row["school_name"]
    key = lambda value: re.sub(r"[^a-z0-9]", "", value.casefold())
    provider_names = re.split(r"\[|\(trading as:", provider, flags=re.I)
    # A CRICOS provider may explicitly list several trading names. Compare
    # whole names in that clause only; a shared city or a substring is not an
    # identity, and an unlabelled 'and' is not evidence of an alias list.
    trading = re.search(r"\(trading\s+as\s*:\s*([^)]*)", provider, re.I)
    if trading:
        provider_names.extend(re.split(r"\s+and\s+", trading.group(1), flags=re.I))
    if key(school_name) in {key(name) for name in provider_names}:
        return ""
    government_codes = {"VIC": "00861K", "NSW": "00588M", "SA": "00018A"}
    state_code = government_codes.get(row["state"])
    if row["sector_key"] == "public" and state_code and f"[{state_code}]" in provider.upper():
        return ""
    return "CoE 提供方与当前最终学校不匹配，请先核对学校主数据"


@synchronized_coe_confirmation
def confirm_school_coe(conn, student_id, acceptance_id, coe_id, actor_id, stamp):
    cycle = conn.execute(
        "SELECT application_cycle_id FROM cycle_final_acceptances WHERE id=? AND student_id=?",
        (acceptance_id, student_id),
    ).fetchone()
    rows = current_school_coe_rows(conn, (cycle[0],)) if cycle else []
    row = next((item for item in rows if item["coe_id"] == coe_id and item["acceptance_id"] == acceptance_id), None)
    if row is None:
        raise ValueError("CoE 与当前申请周期和最终学校不匹配")
    reason = eligibility_reason(row)
    if reason:
        raise ValueError(reason)
    save_confirmation(conn, row, actor_id, stamp)

    from revenue.operational_integration import process_revenue_final_acceptance

    process_revenue_final_acceptance(conn, acceptance_id, actor_id, stamp)


def save_confirmation(conn, row, actor_id, stamp):
    conn.execute("""
        INSERT INTO final_school_coe_confirmations
            (final_acceptance_id,coe_id,evidence_snapshot,confirmed_by,confirmed_at)
        VALUES (?,?,?,?,?)
        ON CONFLICT(final_acceptance_id,coe_id) DO UPDATE SET
            evidence_snapshot=excluded.evidence_snapshot,
            confirmed_by=excluded.confirmed_by, confirmed_at=excluded.confirmed_at
        WHERE evidence_snapshot<>excluded.evidence_snapshot
    """, (row["acceptance_id"], row["coe_id"], evidence_snapshot(row), actor_id, stamp))


def school_coe_review_candidates(conn, cycle_ids, *, today=None, unambiguous_only=False, include_confirmed=False):
    """Find current main-course CoEs and exact-cycle Offers for explicit staff review."""
    if not cycle_ids:
        return []
    from current_coe_evidence import read_course_evidence
    from dashboard_business_time import business_date_iso

    current = read_course_evidence(conn, cycle_ids=cycle_ids).current
    if not current:
        return []
    today = today or datetime.now(ZoneInfo("Australia/Melbourne")).date()
    confirmed = {
        (row["application_cycle_id"], row["coe_id"], row["school_id"])
        for row in current_school_coe_rows(conn, cycle_ids)
        if row["evidence_snapshot"] == evidence_snapshot(row)
    } if include_confirmed else set()
    marks = ",".join("?" for _ in cycle_ids)
    cursor = conn.execute(f"""
        SELECT cycle.id AS application_cycle_id, receipt.id AS offer_event_id, school.id AS school_id,
               receipt.school_name_snapshot, school.state, school.sector_key,
               offer.id AS legacy_offer_id, lower(trim(offer.offer_status)) AS offer_status,
               offer.offer_date, offer.offer_expiry_date, offer.course_start_date,
               coe.id AS coe_id, coe.coe_provider, coe.school_name, coe.coe_course,
               coe.coe_start_date, coe.coe_end_date, coe.file_path,
               document.id AS document_id, document.uploaded_at AS coe_uploaded_at,
               earlier.id AS earlier_acceptance_id
          FROM application_cycles cycle
          JOIN offer_received_events receipt ON receipt.application_cycle_id=cycle.id
               AND receipt.student_id=cycle.student_id
          JOIN offers offer ON offer.id=receipt.legacy_offer_id
               AND offer.application_cycle_id=cycle.id AND offer.student_id=cycle.student_id
          JOIN schools school ON school.id=receipt.school_id AND school.id=offer.school_id
          JOIN coe_oshc coe ON coe.application_cycle_id=cycle.id AND coe.student_id=cycle.student_id
          LEFT JOIN cycle_final_acceptances earlier ON earlier.id=(
               SELECT max(entry.id) FROM cycle_final_acceptances entry WHERE entry.application_cycle_id=cycle.id
          )
          JOIN student_documents document ON document.id=(
               SELECT max(d.id) FROM student_documents d
                WHERE d.student_id=cycle.student_id AND d.file_path=coe.file_path
                  AND upper(d.document_type) IN ('COE','COE_CAAW')
          )
         WHERE cycle.id IN ({marks}) AND cycle.status='active' AND cycle.cycle_type='initial'
           AND cycle.education_stream='school_education'
           AND lower(trim(offer.offer_status)) IN ('received','sent_to_parent','signed','signed_received','accepted','expired')
           AND upper(coe.document_kind) IN ('COE','COE_CAAW')
           AND lower(coalesce((SELECT state FROM offer_received_event_state_events
                WHERE offer_received_event_id=receipt.id ORDER BY occurred_at DESC,id DESC LIMIT 1
                ),'active'))='active'
           AND (earlier.id IS NULL OR ?)
           AND EXISTS (
               SELECT 1 FROM student_documents d WHERE d.student_id=cycle.student_id
                 AND (d.file_path=offer.offer_file_path OR d.file_path=offer.signed_offer_file_path)
                 AND d.document_type IN ('Offer','SignedOffer','OfferAcceptance')
                 AND d.is_active=1 AND d.document_status='active' AND d.voided_at IS NULL
           )
         ORDER BY cycle.id,coe.id,school.id,receipt.id
    """, (*cycle_ids, include_confirmed))
    keys = [column[0] for column in cursor.description]
    groups = {}
    for values in cursor:
        row = dict(zip(keys, values))
        key = (row["application_cycle_id"], row["coe_id"], row["school_id"])
        if row["earlier_acceptance_id"] is not None and key not in confirmed:
            continue
        course_start = business_date_iso(row["course_start_date"])
        if (row["coe_id"] not in current
                or (row["course_start_date"] and course_start != business_date_iso(row["coe_start_date"]))
                or eligibility_reason(row, today)):
            continue
        groups.setdefault(key, []).append(row)

    candidates = []
    for receipts in groups.values():
        # Prefer affirmative evidence, then a known course start. The canonical
        # event ID breaks ties without making one button per historical receipt.
        preferred = max(receipts, key=lambda row: (
            row["offer_status"] == "accepted",
            row["offer_status"] in {"signed", "signed_received"},
            bool(row["course_start_date"]),
            row["offer_status"] != "expired",
            -row["offer_event_id"],
        ))
        candidates.append({**preferred, "legacy_offer_ids": tuple(row["legacy_offer_id"] for row in receipts)})
    if unambiguous_only:
        schools_by_coe = {}
        for row in candidates:
            schools_by_coe.setdefault(row["coe_id"], set()).add(row["school_id"])
        return [row for row in candidates if len(schools_by_coe[row["coe_id"]]) == 1]
    return candidates


def historical_school_coe_rows(conn, student_id, *, today=None):
    cycle_ids = tuple(row[0] for row in conn.execute(
        "SELECT id FROM application_cycles WHERE student_id=? AND status='active'", (student_id,)
    ))
    return school_coe_review_candidates(conn, cycle_ids, today=today)

def confirm_historical_school_coe(conn, student_id, offer_event_id, coe_id, actor, stamp):
    """Record staff confirmation of existing evidence within the caller's transaction."""
    from workflow_offer_events import select_final_acceptance

    matches = [row for row in historical_school_coe_rows(conn, student_id)
               if row["offer_event_id"] == offer_event_id and row["coe_id"] == coe_id]
    if len(matches) != 1:
        raise ValueError("找不到与学校及课程相符的当前 Offer 和有效主课 CoE，请刷新后核对。")
    row = matches[0]
    acceptance = select_final_acceptance(
        conn, row["application_cycle_id"], offer_event_id, selected_at=stamp,
        actor_user_id=actor["id"], actor_name=actor["username"],
    )
    confirm_school_coe(conn, student_id, acceptance.id, coe_id, actor["id"], stamp)
    conn.execute("""
        INSERT INTO audit_logs(user_id,username,action_type,module_name,module_key,
                               record_id,student_id,new_value,status,created_at)
        VALUES (?,?,'historical_final_school_coe_confirmed','coe_oshc','coe_oshc',?,?,?,'success',?)
    """, (actor["id"], actor["username"], coe_id, student_id, json.dumps({
        "application_cycle_id": row["application_cycle_id"], "acceptance_id": acceptance.id,
        "offer_event_id": offer_event_id, "coe_document_id": row["document_id"],
        "coe_uploaded_at": row["coe_uploaded_at"],
    }), stamp))
    return acceptance.id


def language_coe_rows(conn, student_id, cycle_id, acceptance_id=None):
    """Supplementary evidence, kept out of the final-school main-course selector."""
    from current_coe_evidence import read_course_evidence
    from revenue.school_courses import school_coe_course_stage

    current = read_course_evidence(conn, student_id=student_id, cycle_ids=(cycle_id,)).current
    if not current:
        return []
    cursor = conn.execute("""
        SELECT coe.id AS coe_id, cycle.id AS application_cycle_id,
               coe.coe_provider, coe.school_name, coe.coe_course, coe.coe_start_date,
               coe.coe_end_date, coe.file_path, document.id AS document_id,
               confirmation.evidence_snapshot, acceptance.id AS acceptance_id,
               NULL AS sector_key, NULL AS state,
               coalesce(nullif(trim(coe.coe_provider),''), coe.school_name) AS school_name_snapshot
          FROM application_cycles cycle
          JOIN coe_oshc coe ON coe.student_id=cycle.student_id AND coe.application_cycle_id=cycle.id
          JOIN student_documents document ON document.id=(
              SELECT max(d.id) FROM student_documents d
               WHERE d.student_id=coe.student_id AND d.file_path=coe.file_path
                 AND upper(d.document_type) IN ('COE','COE_CAAW')
                 AND d.is_active=1 AND d.document_status='active' AND d.voided_at IS NULL
          )
          LEFT JOIN cycle_final_acceptances acceptance ON acceptance.id=?
               AND acceptance.application_cycle_id=cycle.id AND acceptance.student_id=cycle.student_id
               AND acceptance.acceptance_status='active'
          LEFT JOIN final_school_coe_confirmations confirmation
               ON confirmation.final_acceptance_id=acceptance.id AND confirmation.coe_id=coe.id
         WHERE cycle.id=? AND cycle.student_id=? AND cycle.status='active'
           AND cycle.cycle_type='initial' AND cycle.education_stream='school_education'
           AND upper(coe.document_kind) IN ('COE','COE_CAAW')
           AND (? IS NULL OR acceptance.id IS NOT NULL)
         ORDER BY coe.id
    """, (acceptance_id, cycle_id, student_id, acceptance_id))
    keys = [column[0] for column in cursor.description]
    rows = (dict(zip(keys, values)) for values in cursor)
    return [row for row in rows
            if row["coe_id"] in current and school_coe_course_stage(row["coe_course"]) == "language"
            and not course_document_issue(row)]


@synchronized_coe_confirmation
def confirm_language_coe(conn, student_id, acceptance_id, coe_id, actor_id, stamp):
    cycle = conn.execute("""
        SELECT application_cycle_id FROM cycle_final_acceptances
         WHERE id=? AND student_id=? AND acceptance_status='active'
    """, (acceptance_id, student_id)).fetchone()
    rows = language_coe_rows(conn, student_id, cycle[0], acceptance_id) if cycle else ()
    row = next((item for item in rows if item["coe_id"] == coe_id), None)
    if row is None:
        raise ValueError("语言课程 CoE 或入读依据已变化，请刷新后核对。")
    # The language CoE is not a main-course confirmation. The separate
    # course evidence and finance workflows still own tuition and attendance.
    save_confirmation(conn, row, actor_id, stamp)


def school_coe_batch_rows(conn, student_id, cycle_id, *, allow_historical, include_confirmed=False):
    cycle = conn.execute("""
        SELECT acceptance.id FROM application_cycles cycle
        LEFT JOIN cycle_final_acceptances acceptance ON cycle.id=acceptance.application_cycle_id
             AND cycle.student_id=acceptance.student_id AND acceptance.acceptance_status='active'
        WHERE cycle.id=? AND cycle.student_id=? AND cycle.status='active'
          AND cycle.cycle_type='initial' AND cycle.education_stream='school_education'
    """, (cycle_id, student_id)).fetchone()
    if cycle is None:
        return []
    acceptance_id = cycle[0]
    main = current_school_coe_rows(conn, (cycle_id,)) if acceptance_id else []
    if allow_historical and not acceptance_id:
        main = school_coe_review_candidates(conn, (cycle_id,))
    language = language_coe_rows(conn, student_id, cycle_id, acceptance_id)
    rows = []
    for row in main:
        if include_confirmed or row.get("evidence_snapshot") != evidence_snapshot(row):
            rows.append({**row, "course_kind": "main",
                         "choice": f"main/{row['coe_id']}/{row['offer_event_id']}"})
    for row in language:
        if include_confirmed or row["evidence_snapshot"] != evidence_snapshot(row):
            rows.append({**row, "course_kind": "language", "choice": f"language/{row['coe_id']}"})
    return rows


def confirm_school_coe_batch(conn, student_id, cycle_id, choices, actor, stamp, *, allow_historical):
    """Validate the entire selection; the caller owns the write transaction."""
    available = {row["choice"]: row for row in school_coe_batch_rows(
        conn, student_id, cycle_id, allow_historical=allow_historical, include_confirmed=True,
    )}
    if not choices or any(choice not in available for choice in choices):
        raise ValueError("请选择本轮有效 CoE。若记录已变化，请刷新后核对。")
    selected = [available[choice] for choice in dict.fromkeys(choices)]
    if len({row["coe_id"] for row in selected}) != len(selected):
        raise ValueError("同一份 CoE 只能选择一个主课入读依据。")
    main = [row for row in selected if row["course_kind"] == "main"]
    language = [row for row in selected if row["course_kind"] == "language"]
    acceptance_id = next((row["acceptance_id"] for row in selected if row.get("acceptance_id")), None)
    if acceptance_id is None:
        if not main:
            raise ValueError("请同时选择主课 CoE 以确认本轮最终学校，或先核对主课入读依据。")
        if len({row["offer_event_id"] for row in main}) != 1:
            raise ValueError("所选主课匹配不同的 Offer。请先核对本轮主课的最终学校。")
        first, *main = main
        acceptance_id = confirm_historical_school_coe(
            conn, student_id, first["offer_event_id"], first["coe_id"], actor, stamp,
        )
    for row in main:
        if row.get("evidence_snapshot") != evidence_snapshot(row):
            confirm_school_coe(conn, student_id, acceptance_id, row["coe_id"], actor["id"], stamp)
    for row in language:
        if row["evidence_snapshot"] != evidence_snapshot(row):
            confirm_language_coe(conn, student_id, acceptance_id, row["coe_id"], actor["id"], stamp)
