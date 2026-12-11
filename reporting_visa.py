"""Read-only student and guardian visa facts for operating reports."""

from collections import defaultdict
import json
import re
from urllib.parse import quote

from business_changes import runtime
from dashboard_business_time import business_date_iso
from dashboard_visa_metrics import is_student_visa_case
from reporting_student import education_stages, school_key
from visa_document_lifecycle import case_projection
from visa_documents_candidate import _retired_extraction_ids


_DECISION_LABELS = {"grant": "Granted", "refusal": "Refused"}
_COE_TYPES = {"coe", "coecaaw", "confirmationofenrolment", "certificateofenrolment"}


def _text(value):
    return str(value or "").strip()


def _coe_type(value):
    return re.sub(r"[^a-z]", "", _text(value).casefold()) in _COE_TYPES


def _records(conn, table, column, values, tables):
    if table not in tables:
        return []
    values = tuple(dict.fromkeys(value for value in values if value is not None))
    rows = []
    for index in range(0, len(values), 400):
        batch = values[index:index + 400]
        placeholders = ",".join("?" for _ in batch)
        cursor = conn.execute(f"SELECT * FROM {table} WHERE {column} IN ({placeholders})", batch)
        keys = [item[0] for item in cursor.description]
        rows.extend(dict(zip(keys, raw)) for raw in cursor)
    return rows


def _group(rows, key):
    groups = defaultdict(list)
    for row in rows:
        groups[row[key]].append(row)
    return groups


def _is_guardian(case):
    subclass = _text(case.get("visa_subclass"))
    if subclass:
        return re.search(r"(?<!\d)590(?!\d)", subclass) is not None
    labels = " ".join(_text(case.get(key)) for key in ("visa_type", "case_type")).casefold()
    codes = set(re.findall(r"(?<!\d)\d{3}(?!\d)", labels))
    if codes:
        return codes == {"590"}
    return any(label in labels for label in ("guardian", "陪读", "监护人"))



def _is_student(case):
    if not is_student_visa_case(case):
        return False
    identity = school_key(case.get("visa_subclass") or case.get("visa_type") or case.get("case_type"))
    return bool(re.search(r"(?<!\d)500(?!\d)|\bstudent[\s_-]*visa\b|学生签证|留学签证", identity))


def _audited_grant_date(conn, case_id):
    row = conn.execute("""
        SELECT audit.after_json, audit.occurred_at, staff.id
        FROM visa_document_audit audit
        LEFT JOIN users staff ON staff.id=audit.actor_user_id
        WHERE audit.visa_case_id=? AND audit.action='grant_date_corrected'
          AND audit.document_id IS NULL
        ORDER BY audit.id DESC LIMIT 1
    """, (case_id,)).fetchone()
    if not row or not row[2] or not business_date_iso(row[1]):
        return None
    try:
        value = json.loads(row[0])
    except (TypeError, ValueError):
        return None
    return business_date_iso(value.get("value")) if isinstance(value, dict) else None


def _claimed_kind(case, current):
    labels = [current.get("effective_result")]
    labels.extend(case.get(field) for field in ("result_status", "decision_status", "status"))
    for value in labels:
        for kind, label in _DECISION_LABELS.items():
            if _text(value).casefold() == label.casefold():
                return kind
    return None


def _decision(conn, case, owned_events, retained, current, *, can_project, unified, can_correct):
    """Return a known result, verified business day and any evidence gap."""
    reported = _claimed_kind(case, current)
    kind = (retained or {}).get("decision_type")
    if kind not in _DECISION_LABELS:
        kind = None

    canonical_kinds = {
        event.get("decision_type") for event in owned_events
        if event.get("decision_type") in _DECISION_LABELS
    }
    evidence_kinds = canonical_kinds | ({kind} if kind else set())
    if len(evidence_kinds) > 1 or (current.get("conflict") and (evidence_kinds or reported)):
        return kind or reported or "grant", "", "签证结果记录相互冲突"

    if retained and kind:
        if not retained.get("confirmed_by") or not retained.get("confirmed_at"):
            return kind, "", "缺少工作人员确认记录"
        if retained.get("extraction_id") and retained["extraction_id"] in _retired_extraction_ids(conn, case["id"]):
            return kind, "", "签证结果依据已撤回，待核实"
        canonical_id = retained.get("canonical_event_id")
        if canonical_id and not any(event["id"] == canonical_id for event in owned_events):
            return kind, "", "确认记录与案件归属不一致"

    kind = kind or next(iter(canonical_kinds), None)
    manual = current.get("effective_result") if current.get("manual_override") else None
    if kind and manual and manual != _DECISION_LABELS[kind]:
        return kind, "", "签证结果记录相互冲突"

    dates = {business_date_iso(event.get("decision_date")) for event in owned_events
             if event.get("decision_type") == kind and event.get("confirmed_at")}
    dates.discard(None)
    if len(dates) > 1:
        return kind, "", "签证决定日期相互冲突"
    day = business_date_iso((retained or {}).get("decision_date")) or next(iter(dates), "")

    # Current projection can withdraw support for a recorded grant or flag a
    # proposal for review. It cannot establish a decision or replace its date.
    if can_project and not case.get("archived_at"):
        projection = case_projection(conn, case["id"], read_text=lambda _: "")
        if kind is None and projection["result_status"] == "Granted":
            reported = reported or "grant"
        if unified and kind == "grant" and projection["result_status"] != "Granted":
            return kind, "", "下签结果依据须按案件当前确认规则复核"

    if kind == "grant" and can_correct and (day or retained or any(
        event.get("confirmed_at") for event in owned_events
    )):
        day = _audited_grant_date(conn, case["id"]) or day
    if kind and day:
        return kind, day, ""
    if kind:
        return kind, "", "缺少可核实的签证决定日期"
    if reported:
        return reported, "", "缺少可核实的签证决定依据"
    return None, "", ""


def _explicit_coe_links(links, checklist, documents, case, decision_day):
    linked = []
    for link in links:
        if (_text(link.get("status") or "Linked").casefold() != "linked"
                or link.get("used_in_this_case", 1) != 1
                or school_key(link.get("source")) == "application file center"
                or "auto matched" in school_key(link.get("notes"))):
            continue
        source = documents.get(link.get("student_document_id") or link.get("document_id"))
        if not source or source.get("student_id") != case.get("student_id"):
            continue
        source_status = school_key(source.get("document_status"))
        void_day = business_date_iso(source.get("voided_at"))
        later_withdrawal = bool(
            decision_day and void_day and void_day >= decision_day
            and _text(source.get("void_reason")).startswith("[source-material-withdrawal] ")
        )
        if (source_status in {"deleted", "pending", "pending_review"}
                or ((source_status == "voided" or source.get("voided_at")) and not later_withdrawal)):
            continue
        item = checklist.get(_text(link.get("document_role")))
        if item and item.get("visa_case_id") != case["id"]:
            continue
        if item and not (
            _coe_type(item.get("document_type"))
            or _text(item.get("item_key")).endswith("_coe")
        ):
            continue
        source_type = school_key(source.get("document_type"))
        if source_type and not (_coe_type(source_type) or source_type == "visamaterialchecklist"):
            continue
        if _coe_type(source_type) or item or _coe_type(link.get("document_type")):
            linked.append(source)
    return linked


def _case_school(case, sources, coe_by_document, coe_by_path):
    issuers = {}
    stage_values = []
    for document in sources:
        matching = coe_by_document.get(document["id"], ())
        if not matching and document.get("file_path"):
            matching = coe_by_path.get((case["student_id"], document["file_path"]), ())
        owned = [row for row in matching if row.get("student_id") == case["student_id"]]
        if not owned:
            return "", (), "所用 CoE 缺少可核实的签发学校"
        for coe in owned:
            issuer = _text(coe.get("school_name") or coe.get("coe_provider"))
            if not issuer:
                return "", (), "所用 CoE 缺少可核实的签发学校"
            issuers[school_key(issuer)] = issuer
            stage_values.extend((coe.get("letter_year_level"), coe.get("coe_course_level"),
                                 coe.get("coe_course")))
    if len(issuers) > 1:
        return "", (), "案件关联多所学校的 CoE，无法核实实际所用学校"
    if not issuers:
        return "", (), "缺少签证实际所用 CoE 的确认关联"
    return next(iter(issuers.values())), education_stages(*stage_values), ""


def load_visa_metrics(conn, students):
    """Return case-owned grant, refusal and subclass 590 rows for scoped students."""
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    cases = _records(conn, "visa_cases", "student_id", students, tables)
    if not cases:
        return []

    case_ids = [case["id"] for case in cases]
    cycles = {row["id"]: row for row in _records(
        conn, "application_cycles", "id", (case.get("application_cycle_id") for case in cases), tables)}
    transfer_owners = {
        row["id"]: row["student_id"] for row in _records(
            conn, "student_cases", "id", (row.get("source_student_case_id") for row in cycles.values()), tables
        ) if row.get("case_type") == "transfer"
    }
    transfer_levels = {row["case_id"]: row.get("application_year_level") for row in _records(
        conn, "transfer_cases", "case_id", transfer_owners, tables
    )}
    events = _group(_records(conn, "visa_decision_events", "visa_case_id", case_ids, tables), "visa_case_id")
    retained = {row["visa_case_id"]: row for row in _records(
        conn, "visa_case_confirmed_decisions", "visa_case_id", case_ids, tables)}
    current = {row["visa_case_id"]: row for row in _records(
        conn, "visa_result_status_current", "visa_case_id", case_ids, tables)}
    links = _group(_records(conn, "visa_case_document_links", "visa_case_id", case_ids, tables), "visa_case_id")
    checklist = {f"material_item:{row['id']}": row for row in _records(
        conn, "visa_checklist_items", "visa_case_id", case_ids, tables)}
    documents = {row["id"]: row for row in _records(
        conn, "student_documents", "id",
        (link.get("student_document_id") or link.get("document_id")
         for case_links in links.values() for link in case_links), tables)}
    coe_records = {
        row["id"]: row for row in _records(conn, "coe_oshc", "student_id", students, tables)
        if _coe_type(row.get("document_kind"))
    }
    coe_by_path = defaultdict(list)
    for row in coe_records.values():
        if row.get("file_path"):
            coe_by_path[(row["student_id"], row["file_path"])].append(row)
    coe_by_document = defaultdict(list)
    for confirmation in _records(conn, "transfer_coe_confirmations", "coe_oshc_id", coe_records, tables):
        if confirmation.get("document_id"):
            coe_by_document[confirmation["document_id"]].append(coe_records[confirmation["coe_oshc_id"]])

    can_project = {"visa_case_documents", "visa_letter_extractions", "visa_document_audit"} <= tables
    audit_columns = {row[1] for row in conn.execute("PRAGMA table_info(visa_document_audit)")}
    can_correct = "users" in tables and {
        "id", "visa_case_id", "document_id", "action", "after_json", "occurred_at", "actor_user_id",
    } <= audit_columns
    unified = runtime.enabled(conn)
    rows = []
    for case in cases:
        case_id, student_id = case["id"], case["student_id"]
        guardian = _is_guardian(case)
        if student_id not in students or (not guardian and not _is_student(case)):
            continue
        cycle_id = case.get("application_cycle_id")
        cycle = cycles.get(cycle_id, {})
        owned = cycle_id is None or cycle.get("student_id") == student_id
        owned_events = [row for row in events.get(case_id, ())
                        if row.get("student_id") == student_id and row.get("application_cycle_id") == cycle_id]
        kind, day, issue = _decision(conn, case, owned_events, retained.get(case_id),
                                     current.get(case_id, {}),
                                     can_project=can_project and owned, unified=unified,
                                     can_correct=can_correct and owned)
        if not kind or (guardian and kind != "grant"):
            continue
        if not owned:
            day, issue = "", "签证案件与申请周期的学生归属不一致"

        school, stages = "", ()
        if not guardian and owned:
            sources = _explicit_coe_links(links.get(case_id, ()), checklist, documents, case, day)
            school, stages, school_issue = _case_school(case, sources, coe_by_document, coe_by_path)
            source_case_id = cycle.get("source_student_case_id")
            transfer_level = transfer_levels.get(source_case_id) if transfer_owners.get(source_case_id) == student_id else None
            stages = stages or education_stages(cycle.get("education_stream"), transfer_level)
            if kind == "grant":
                issue = issue or school_issue
            if not stages:
                issue = issue or "缺少可核实的申请学段"
        metric = "guardian" if guardian else kind
        student_href = f"/students/{quote(student_id, safe='')}"
        href = f"{student_href}/visa-cases/{case_id}?visa_tab=visa_result"
        if case.get("archived_at"):
            href = f"{student_href}?tab=visa"
            if cycle_id is not None and owned:
                href += f"&application_cycle_id={cycle_id}"
        rows.append({
            "metric": metric, "source_id": str(case_id), "student_id": student_id,
            "date": day, "countable": bool(day), "status": _DECISION_LABELS[kind],
            "school": school, "school_key": school_key(school), "stages": stages,
            "issue": issue, "href": href,
            "label": _text(case.get("applicant_name") or case.get("guardian_applicant")) if guardian else "",
        })
    return rows
