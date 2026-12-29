"""Batch loader for authoritative cycle-owned workflow facts."""

from __future__ import annotations

import sqlite3
from typing import Iterable

from application_withdrawal import REAPPLICATION_PREDECESSOR
from dashboard_visa_metrics import is_student_visa_case
from snapshot_read_cache import dashboard_snapshot_cache
from workflow_resolver import WorkflowFacts
from visa_dashboard_retry import load_retries, retry_key


def _ids(values: Iterable[int]) -> tuple[int, ...]:
    return tuple(dict.fromkeys(int(value) for value in values))


def _placeholders(values: tuple[int, ...]) -> str:
    return ",".join("?" for _ in values)


def _columns(conn, table):
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


def _load_higher_education_facts(conn,ids,state):
    from business_changes.runtime import enabled
    if not enabled(conn) or 'education_stream' not in _columns(conn,'application_cycles'):return
    marks=_placeholders(ids)
    rows=conn.execute(f'''SELECT id,cycle_type FROM application_cycles
        WHERE id IN ({marks}) AND education_stream='higher_education' ''',ids).fetchall()
    if not rows:return
    higher_ids=tuple(int(row[0]) for row in rows);higher_marks=_placeholders(higher_ids)
    for cycle_id,cycle_type in rows:
        values=state[int(cycle_id)]
        values['education_stream']='higher_education'
        # Progression retains its explicit business classification/contract gate.
        if cycle_type=='initial':values['contract_gate_status']='not_required'
        values.update(plan_exists=False,plan_sent=False,plan_confirmed=False,submitted_application_count=0)
    if _columns(conn,'higher_education_plans') and _columns(conn,'higher_education_plan_items'):
        for cycle_id,exists,has_items,confirmed in conn.execute(f'''SELECT p.application_cycle_id,
            count(DISTINCT p.id),count(i.id),max(CASE WHEN p.status IN ('Confirmed','Converted') THEN 1 ELSE 0 END)
            FROM higher_education_plans p LEFT JOIN higher_education_plan_items i ON i.plan_id=p.id
            WHERE p.application_cycle_id IN ({higher_marks}) AND p.status IN ('Draft','Confirmed','Converted')
            GROUP BY p.application_cycle_id''',higher_ids):
            state[int(cycle_id)].update(plan_exists=bool(exists),plan_sent=bool(has_items),plan_confirmed=bool(confirmed))
    if _columns(conn,'higher_education_applications'):
        for cycle_id,count in conn.execute(f'''SELECT application_cycle_id,count(*) FROM higher_education_applications
            WHERE application_cycle_id IN ({higher_marks}) AND is_current=1
            AND lower(status) NOT IN ('draft','withdrawn') GROUP BY application_cycle_id''',higher_ids):
            state[int(cycle_id)]['submitted_application_count']=int(count)
    from higher_education_workflow_adapter import confirmed_higher_education_coe_cycles, legacy_higher_education_coe_schools
    confirmed = confirmed_higher_education_coe_cycles(conn, higher_ids)
    legacy_coe = legacy_higher_education_coe_schools(conn, higher_ids)
    for cycle_id, cycle_type in rows:
        if cycle_type == 'initial':
            state[int(cycle_id)]['final_school_coe_confirmed'] = int(cycle_id) in confirmed or int(cycle_id) in legacy_coe
            if int(cycle_id) in legacy_coe:
                state[int(cycle_id)].update(final_acceptance_selected=True, signed_offer_completed=True,
                    actionable_offer_count=max(1,state[int(cycle_id)]['actionable_offer_count']), coe_exists=True)


def _load_student_visa_facts(conn, ids, state):
    from business_changes.runtime import enabled
    unified_visa = enabled(conn)
    marks = _placeholders(ids)
    columns = _columns(conn, "visa_cases")
    decisions = {
        (row[0], row[1]): row[2] for row in conn.execute(
            f"""SELECT application_cycle_id, visa_case_id, decision_type
                  FROM visa_decision_events WHERE application_cycle_id IN ({marks})""", ids
        )
    }
    current = {}
    retries = load_retries(conn, ids)
    if _columns(conn, "visa_result_status_current"):
        current = {
            row[0]: (row[1], row[2]) for row in conn.execute(
                f"""SELECT result.visa_case_id,result.effective_result,result.source_event_id
                      FROM visa_result_status_current result JOIN visa_cases visa ON visa.id=result.visa_case_id
                     WHERE visa.application_cycle_id IN ({marks})""", ids
            )
        }
    cursor = conn.execute(
        f"SELECT * FROM visa_cases WHERE application_cycle_id IN ({marks}) ORDER BY id DESC", ids
    )
    from cycle_closure import available as cycle_closure_available
    separate_closure = cycle_closure_available(conn)
    keys = tuple(column[0] for column in cursor.description)
    selected = {}
    for row in cursor:
        case = dict(zip(keys, row))
        cycle_id = case["application_cycle_id"]
        if (str(case["student_id"]) != state[cycle_id]["student_id"] or case.get("archived_at")
                or (not unified_visa and str(case.get("status") or "").strip().lower() in {"draft", "withdrawn", "cancelled"})
                or not is_student_visa_case(case)):
            continue
        case_id = case["id"]
        decision = decisions.get((cycle_id, case_id))
        result, source_event = current.get(case_id, (None, None))
        if unified_visa:
            from visa_business_state import resolve_case_state
            authority = resolve_case_state(conn,case)
            result, source_event = authority['result'], authority['source_event_id']
        if result is not None:
            decision = {"Granted": "grant", "Refused": "refusal"}.get(result)
        case.update(effective_result=result, source_event_id=source_event)
        resumed = retry_key(case)
        if (resumed and retries.get((case_id, str(case["student_id"]))) == resumed
                or result == "Withdrawn"):
            continue
        date = str(case.get("actual_lodgement_date") or "").strip()
        lodged = bool(date) and (
            "lodgement_recorded_at" not in columns
            or bool(case.get("lodgement_recorded_at") and
                    (case.get("lodged_by_user_id") or str(case.get("lodged_by_name") or "").strip()))
        )
        if unified_visa:
            lodged = authority['formally_lodged']
        if not (lodged or decision):
            continue
        # A new draft must not displace the student's latest evidenced application.
        rank = (date if lodged else "", case_id)
        if cycle_id not in selected or rank > selected[cycle_id]:
            selected[cycle_id] = rank
            state[cycle_id]["visa_submitted"] = lodged or bool(separate_closure and decision)
            state[cycle_id]["visa_decision"] = None if separate_closure else decision


def load_workflow_facts(
    conn: sqlite3.Connection, cycle_ids: Iterable[int]
) -> dict[int, WorkflowFacts]:
    """Load all facts in a fixed number of batch queries."""

    ids = _ids(cycle_ids)
    if not ids:
        return {}
    snapshot = dashboard_snapshot_cache(conn)
    if snapshot is None:
        return _load_workflow_facts(conn, ids)
    by_cycle = snapshot.setdefault('workflow_facts', {})
    missing = tuple(cycle_id for cycle_id in ids if cycle_id not in by_cycle)
    if missing:
        loaded = _load_workflow_facts(conn, missing)
        by_cycle.update((cycle_id, loaded.get(cycle_id)) for cycle_id in missing)
    return {cycle_id: by_cycle[cycle_id] for cycle_id in sorted(ids) if by_cycle[cycle_id] is not None}


def _load_workflow_facts(conn: sqlite3.Connection, ids: tuple[int, ...]) -> dict[int, WorkflowFacts]:
    marks = _placeholders(ids)
    cycle_rows = conn.execute(
        f"""
        SELECT id,cycle_uid,student_id,parent_form_token,status,outcome,cycle_type,
               source_student_case_id
        FROM application_cycles WHERE id IN ({marks}) ORDER BY id
        """,
        ids,
    ).fetchall()
    state: dict[int, dict] = {}
    has_progression_aggregation = all(
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (table,),
        ).fetchone() is not None
        for table in (
            "progression_pathway_acceptances",
            "progression_pathway_components",
            "progression_document_links",
        )
    )
    progression_cycle_ids: set[int] = set()
    for row in cycle_rows:
        cycle_id = int(row[0])
        student_id = str(row[2]) if row[2] is not None else None
        state[cycle_id] = {
            "cycle_id": cycle_id,
            "cycle_uid": str(row[1]),
            "student_id": student_id,
            "entity_kind": "student" if student_id else "workflow_case",
            "cycle_status": str(row[4]),
            "cycle_outcome": str(row[5]) if row[5] is not None else None,
            "cycle_type": str(row[6]),
            "source_case_id": int(row[7]) if row[7] is not None else None,
            "contract_gate_status": None,
            "parent_form_exists": row[3] is not None,
            "parent_form_submitted": False,
            "student_exists": student_id is not None,
            "contract_exists": False,
            "contract_ready_for_signature": False,
            "contract_signed": False,
            "plan_exists": False,
            "plan_sent": False,
            "plan_confirmed": False,
            "submitted_application_count": 0,
            "actionable_offer_count": 0,
            "final_acceptance_selected": False,
            "signed_offer_completed": False,
            "payment_completed": False,
            "submitted_back_to_final_school": False,
            "coe_exists": False,
            "visa_submitted": False,
            "visa_decision": None,
        }
        if str(row[6]) == "progression" and has_progression_aggregation:
            progression_cycle_ids.add(cycle_id)
    if not state:
        return {}

    from canonical_acceptance import active_acceptance_predicate

    active_acceptance = active_acceptance_predicate(conn, alias="acceptance")
    for row in conn.execute(
        f"""
        SELECT cycle.id,token.submitted_at
        FROM application_cycles AS cycle
        LEFT JOIN parent_form_tokens AS token ON token.token=cycle.parent_form_token
        WHERE cycle.id IN ({marks})
        """,
        ids,
    ).fetchall():
        state[int(row[0])]["parent_form_submitted"] = row[1] is not None

    if {"id", "record_id", "student_id", "module_name", "action_type", "status"} <= _columns(conn, "audit_logs"):
        for (cycle_id,) in conn.execute(
            f"""SELECT fresh.id FROM application_cycles AS fresh
                WHERE fresh.id IN ({marks}) AND fresh.status='active' AND fresh.cycle_type='initial'
                  AND fresh.parent_form_token IS NOT NULL AND {REAPPLICATION_PREDECESSOR}""",
            ids,
        ):
            state[int(cycle_id)]["requires_fresh_parent_form"] = True

    # Older fixtures predate online signatures. In current databases, a saved
    # signature is authoritative even if PDF generation left the contract Sent.
    has_signatures = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='contract_signatures'"
    ).fetchone() is not None
    saved_signature = "0"
    archive_complete = "1"
    if has_signatures:
        saved_signature = """EXISTS (
            SELECT 1 FROM contract_signatures signature
             WHERE signature.contract_id=contract.id
               AND signature.student_id=contract.student_id
               AND signature.status='signed')"""
        archive_complete = """COALESCE((
            SELECT COALESCE(signature.archive_status, '')='archived'
              FROM contract_signatures signature
             WHERE signature.contract_id=contract.id
               AND signature.student_id=contract.student_id
               AND signature.status='signed'
             ORDER BY signature.id DESC LIMIT 1), 1)"""
    report_columns = _columns(conn, "school_plan_reports")
    # Unconfirmed legacy reports receive canonical ownership upon confirmation.
    # Until then, only expose current reports created during this student's initial cycle.
    current_unconfirmed_report = (
        """OR (
            cycle.cycle_type='initial' AND cycle.status='active'
            AND report.application_cycle_id IS NULL AND report.is_current=1
            AND report.status IN ('active','generated','shared','viewed')
            AND julianday(report.created_at) >= julianday(cycle.opened_at)
        )"""
        if {"created_at", "is_current", "status"} <= report_columns else ""
    )
    link_columns = _columns(conn, "contract_signing_links")
    live_signing = "signing.id IS NOT NULL"
    if "expires_at" in link_columns:
        live_signing += " AND signing.status='active' AND julianday(signing.expires_at)>julianday('now')"
        if "invalidated_at" in link_columns:
            live_signing += " AND coalesce(signing.invalidated_at,'')=''"
    contract_columns = _columns(conn, "contracts")
    active_contract = "".join(
        f" AND coalesce(contract.{column},'')=''"
        for column in ("deleted_at", "voided_at", "superseded_by_contract_id")
        if column in contract_columns
    )
    sent_fallback = "OR contract.contract_status='Sent'" if "expires_at" not in link_columns else ""
    for row in conn.execute(
        f"""
        SELECT contract.application_cycle_id,
               count(*),
               max(CASE WHEN ({live_signing})
                          OR contract.signed_at IS NOT NULL
                          OR contract.fully_executed_at IS NOT NULL
                          {sent_fallback}
                          OR contract.contract_status IN ('ParentSigned','FullyExecuted')
                        THEN 1 ELSE 0 END),
               max(CASE WHEN contract.signed_at IS NOT NULL
                          OR contract.fully_executed_at IS NOT NULL
                          OR contract.contract_status IN ('ParentSigned','FullyExecuted')
                          OR {saved_signature}
                        THEN 1 ELSE 0 END),
               max(CASE WHEN (contract.contract_status='FullyExecuted'
                              OR contract.fully_executed_at IS NOT NULL)
                             AND {archive_complete}
                        THEN 1 ELSE 0 END)
        FROM contracts AS contract
        LEFT JOIN contract_signing_links AS signing ON signing.contract_id=contract.id
        WHERE contract.application_cycle_id IN ({marks}) {active_contract}
          AND lower(contract.contract_status) NOT IN ('deleted','voided','revoked','superseded')
        GROUP BY contract.application_cycle_id
        """,
        ids,
    ).fetchall():
        values = state[int(row[0])]
        values["contract_exists"] = int(row[1]) > 0
        values["contract_ready_for_signature"] = bool(row[2])
        values["contract_signed"] = bool(row[3])
        values["contract_execution_pending"] = bool(row[3]) and not bool(row[4])

    progression_case_columns = {
        str(row[1])
        for row in conn.execute("PRAGMA table_info('progression_cases')")
    }
    if progression_cycle_ids and {
        "business_type", "source_contract_id"
    }.issubset(progression_case_columns):
        progression_ids = tuple(sorted(progression_cycle_ids))
        progression_marks = _placeholders(progression_ids)
        contract_columns = {
            str(row[1]) for row in conn.execute("PRAGMA table_info('contracts')")
        }
        deleted = "contract.deleted_at" if "deleted_at" in contract_columns else "NULL"
        voided = "contract.voided_at" if "voided_at" in contract_columns else "NULL"
        for row in conn.execute(
            f"""SELECT cycle.id,cycle.student_id,progression.business_type,
                       progression.source_contract_id,contract.student_id,
                       contract.contract_type,contract.contract_status,
                       {deleted},{voided}
                  FROM application_cycles AS cycle
                  JOIN progression_cases AS progression
                    ON progression.case_id=cycle.source_student_case_id
                  LEFT JOIN contracts AS contract
                    ON contract.id=progression.source_contract_id
                 WHERE cycle.id IN ({progression_marks})""",
            progression_ids,
        ).fetchall():
            values = state[int(row[0])]
            business_type = str(row[2]) if row[2] is not None else None
            source_contract_id = row[3]
            if business_type == "higher_education" and source_contract_id is None:
                gate_status = "not_required"
            elif business_type is None:
                gate_status = "unclassified"
            elif business_type == "school_progression" and source_contract_id is None:
                gate_status = "waiting_contract_creation"
            elif (
                business_type != "school_progression"
                or row[4] is None
                or str(row[4]) != str(row[1])
                or str(row[5] or "") != "LocalStudentApplicationContract"
                or row[7] is not None
                or row[8] is not None
            ):
                gate_status = "invalid_ownership"
            elif str(row[6] or "") == "FullyExecuted":
                gate_status = "complete"
            elif str(row[6] or "") == "ParentSigned":
                gate_status = "waiting_aaie_execution"
            else:
                gate_status = "waiting_parent_signature"
            values["contract_gate_status"] = gate_status

    link_columns = _columns(conn, "school_plan_report_links")
    live_link = ["link.status='active'" if "status" in link_columns else "0"]
    if "expires_at" in link_columns:
        live_link.append("julianday(link.expires_at)>julianday('now')")
    if "invalidated_at" in link_columns:
        live_link.append("coalesce(link.invalidated_at,'')=''")
    confirmed = "confirmation.id IS NOT NULL"
    if "status" in _columns(conn, "school_plan_report_confirmations"):
        confirmed += " AND confirmation.status='confirmed'"
    for row in conn.execute(
        f"""
        SELECT cycle.id,
               count(*),
               max(CASE WHEN {" AND ".join(live_link)} THEN 1 ELSE 0 END),
               max(CASE WHEN {confirmed} THEN 1 ELSE 0 END)
        FROM application_cycles AS cycle
        JOIN school_plan_reports AS report ON report.student_id=cycle.student_id
        LEFT JOIN school_plan_report_links AS link ON link.report_id=report.id
        LEFT JOIN school_plan_report_confirmations AS confirmation
          ON confirmation.report_id=report.id
        WHERE cycle.id IN ({marks})
          AND (
            (report.application_cycle_id=cycle.id AND report.cycle_is_current=1)
            {current_unconfirmed_report}
          )
        GROUP BY cycle.id
        """,
        ids,
    ).fetchall():
        values = state[int(row[0])]
        values["plan_exists"] = int(row[1]) > 0
        values["plan_sent"] = bool(row[2])
        values["plan_confirmed"] = bool(row[3])

    for row in conn.execute(
        f"""
        SELECT application_cycle_id,count(*) FROM (
          SELECT application_cycle_id,id FROM public_application_groups
          WHERE application_cycle_id IN ({marks}) AND status<>'draft'
          UNION ALL
          SELECT application_cycle_id,id FROM private_school_applications
          WHERE application_cycle_id IN ({marks}) AND status<>'not_submitted'
        ) GROUP BY application_cycle_id
        """,
        (*ids, *ids),
    ).fetchall():
        state[int(row[0])]["submitted_application_count"] = int(row[1])

    offer_columns = _columns(conn, "offers")
    event_columns = _columns(conn, "offer_received_events")
    invalid = "'void','voided','cancelled','canceled','rejected','declined','withdrawn','expired','superseded','invalid_record','invalidrecord'"
    joins = ["LEFT JOIN offers legacy ON legacy.id=event.legacy_offer_id"]
    eligible = []
    if "offer_status" in offer_columns:
        eligible.append(f"(legacy.id IS NULL OR lower(trim(coalesce(legacy.offer_status,''))) NOT IN ({invalid}))")
    if "higher_education_offer_id" in event_columns and _columns(conn, "higher_education_offers"):
        joins.append("LEFT JOIN higher_education_offers higher ON higher.id=event.higher_education_offer_id")
        eligible.append(f"(higher.id IS NULL OR lower(trim(higher.status)) NOT IN ({invalid}))")
    for cycle_id, count in conn.execute(
        f"""SELECT event.application_cycle_id,count(*) FROM offer_received_events event
             {" ".join(joins)}
             WHERE event.application_cycle_id IN ({marks}) AND {" AND ".join(eligible) or "1"}
             GROUP BY event.application_cycle_id""", ids
    ):
        state[cycle_id]["actionable_offer_count"] = count

    for row in conn.execute(
        f"""
        SELECT acceptance.application_cycle_id,
               acceptance.signed_offer_completed_at,
               acceptance.payment_completed_at,
               submission.id
        FROM cycle_final_acceptances AS acceptance
        LEFT JOIN final_school_submission_events AS submission
          ON submission.final_acceptance_id=acceptance.id
        WHERE acceptance.application_cycle_id IN ({marks})
          AND {active_acceptance}
        """,
        ids,
    ).fetchall():
        values = state[int(row[0])]
        values["final_acceptance_selected"] = True
        values["signed_offer_completed"] = row[1] is not None
        values["payment_completed"] = row[2] is not None
        values["submitted_back_to_final_school"] = row[3] is not None

    if progression_cycle_ids:
        progression_ids = tuple(sorted(progression_cycle_ids))
        progression_marks = _placeholders(progression_ids)
        for row in conn.execute(
            f"""SELECT pathway.application_cycle_id,count(*),
                       sum(CASE WHEN component.accepted_progression_offer_id IS NULL
                                  OR component.canonical_offer_event_id IS NULL
                                THEN 1 ELSE 0 END),
                       sum(CASE WHEN signed.id IS NULL
                                  OR signed.status<>'confirmed'
                                THEN 1 ELSE 0 END),
                       sum(CASE WHEN payment.id IS NULL
                                  OR payment.status NOT IN ('confirmed','not_applicable')
                                THEN 1 ELSE 0 END),
                       sum(CASE WHEN component.coe_record_id IS NULL
                                THEN 1 ELSE 0 END)
                  FROM progression_pathway_acceptances AS pathway
                  JOIN progression_pathway_components AS component
                    ON component.pathway_id=pathway.id
                  LEFT JOIN progression_document_links AS signed
                    ON signed.id=component.signed_offer_document_link_id
                  LEFT JOIN progression_document_links AS payment
                    ON payment.id=component.payment_document_link_id
                 WHERE pathway.application_cycle_id IN ({progression_marks})
                   AND pathway.status='accepted'
                   AND component.active_final=1
                   AND component.component_role='required'
                 GROUP BY pathway.application_cycle_id""",
            progression_ids,
        ).fetchall():
            values = state[int(row[0])]
            component_count = int(row[1])
            accepted = 1 <= component_count <= 3 and int(row[2] or 0) == 0
            values["final_acceptance_selected"] = accepted
            values["signed_offer_completed"] = (
                accepted and int(row[3] or 0) == 0
            )
            values["payment_completed"] = (
                accepted and int(row[4] or 0) == 0
            )
            values["coe_exists"] = accepted and int(row[5] or 0) == 0

    for row in conn.execute(
        f"""
        SELECT application_cycle_id,count(*) FROM coe_oshc
        WHERE application_cycle_id IN ({marks}) AND upper(document_kind) IN ('COE','COE_CAAW')
        GROUP BY application_cycle_id
        """,
        ids,
    ).fetchall():
        if int(row[0]) not in progression_cycle_ids:
            state[int(row[0])]["coe_exists"] = int(row[1]) > 0

    if conn.execute(
        "SELECT 1 FROM sqlite_master WHERE name='final_school_coe_confirmations' AND type='table'"
    ).fetchone():
        from final_school_coe import current_school_coe_rows, evidence_snapshot

        school_cycles = tuple(
            int(row[0]) for row in conn.execute(
                f"""SELECT id FROM application_cycles WHERE id IN ({marks})
                     AND cycle_type='initial' AND education_stream='school_education'""", ids
            )
        )
        for cycle_id in school_cycles:
            values = state[cycle_id]
            values["final_school_coe_confirmed"] = False
            if values["coe_exists"]:
                values["final_school_coe_issue"] = (
                    "请核对 CoE 与当前最终学校" if values["final_acceptance_selected"]
                    else "已有 CoE，待确认最终学校"
                )
        for record in current_school_coe_rows(conn, school_cycles):
            values = state[record["application_cycle_id"]]
            if record["evidence_snapshot"] == evidence_snapshot(record):
                values["final_school_coe_confirmed"] = True
                values["final_school_coe_issue"] = None
            elif not values["final_school_coe_confirmed"]:
                values["final_school_coe_issue"] = "待确认最终学校及 CoE"

    _load_higher_education_facts(conn, ids, state)
    _load_student_visa_facts(conn, ids, state)
    from higher_education_workflow_adapter import visa_only_cycle_ids
    for cycle_id in visa_only_cycle_ids(conn, ids):
        state[cycle_id]['school_application_applicable'] = False

    return {cycle_id: WorkflowFacts(**values) for cycle_id, values in state.items()}
