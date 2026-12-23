"""Compatibility-safe hooks from existing CRM authoritative write boundaries."""

from __future__ import annotations

from revenue.operational_orchestrator import RevenueOperationalOrchestrator


def _active_after_cutover(connection, occurred_at: str) -> bool:
    present = {
        row[0] for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'revenue_%'"
        ).fetchall()
    }
    if not {
        "revenue_module_state", "revenue_commercial_cases", "revenue_fee_items"
    }.issubset(present):
        return False
    state = connection.execute(
        "SELECT status,cutover_at FROM revenue_module_state WHERE id=1"
    ).fetchone()
    if not state or state[0] != "active" or not state[1]:
        return False
    return connection.execute(
        "SELECT julianday(?)>=julianday(?)", (occurred_at, state[1])
    ).fetchone()[0] == 1


def _actor_role(connection, actor_user_id: int) -> str:
    try:
        row = connection.execute(
            """SELECT r.name FROM users u JOIN roles r ON r.id=u.role_id
                WHERE u.id=?""",
            (int(actor_user_id),),
        ).fetchone()
    except Exception:
        row = None
    return str(row[0]) if row else "System"


def process_revenue_contract_completion(
    connection, contract_id: int, actor_user_id: int, occurred_at: str
):
    if not _active_after_cutover(connection, occurred_at):
        return None
    return RevenueOperationalOrchestrator(
        connection, actor_user_id, _actor_role(connection, actor_user_id),
        trusted_authoritative_event=True,
    ).contract_fully_executed(contract_id)


def process_revenue_visa_change(
    connection, visa_case_id: int, actor_user_id: int, occurred_at: str
):
    if not _active_after_cutover(connection, occurred_at):
        return None
    return RevenueOperationalOrchestrator(
        connection, actor_user_id, _actor_role(connection, actor_user_id),
        trusted_authoritative_event=True,
    ).visa_case_changed(visa_case_id)


def process_revenue_offer_received(
    connection, offer_event_id: int, actor_user_id: int, occurred_at: str
):
    if not _active_after_cutover(connection, occurred_at):
        return None
    return RevenueOperationalOrchestrator(
        connection, actor_user_id, _actor_role(connection, actor_user_id),
        trusted_authoritative_event=True,
    ).offer_received(offer_event_id)


def process_revenue_final_acceptance(
    connection, acceptance_id: int, actor_user_id: int, occurred_at: str,
    *, require_existing_case: bool = False,
):
    if not _active_after_cutover(connection, occurred_at):
        return None
    if require_existing_case and not connection.execute(
        """SELECT 1 FROM cycle_final_acceptances AS acceptance
             JOIN revenue_commercial_cases AS commercial
               ON commercial.application_cycle_id=acceptance.application_cycle_id
              AND commercial.student_id=acceptance.student_id
            WHERE acceptance.id=?""", (acceptance_id,),
    ).fetchone():
        # The Transfer source workflow owns creation of its Revenue case.
        return None
    return RevenueOperationalOrchestrator(
        connection, actor_user_id, _actor_role(connection, actor_user_id),
        trusted_authoritative_event=True,
    ).final_acceptance_selected(acceptance_id)


def process_revenue_coe_change(
    connection, coe_id: int, actor_user_id: int, occurred_at: str
):
    if not _active_after_cutover(connection, occurred_at):
        return None
    return RevenueOperationalOrchestrator(
        connection, actor_user_id, _actor_role(connection, actor_user_id),
        trusted_authoritative_event=True,
    ).coe_changed(coe_id)


def process_revenue_higher_education_change(
    connection, application_id: int, actor_user_id: int, occurred_at: str
):
    if not _active_after_cutover(connection, occurred_at):
        return None
    return RevenueOperationalOrchestrator(
        connection, actor_user_id, _actor_role(connection, actor_user_id),
        trusted_authoritative_event=True,
    ).higher_education_changed(application_id)


def resume_student_category_revenue(connection, student_id, token, actor_user_id, occurred_at):
    """Revisit authoritative events deferred while the advisor checked the category."""
    if not _active_after_cutover(connection, occurred_at):
        return
    from revenue.parent_guardian_intake import record_parent_guardian_intake

    # A fee may already have been created when a signed transfer established
    # its current round. Replaying its authoritative event is idempotent.
    cycle_scope = """
        SELECT id FROM application_cycles
        WHERE student_id=? AND (status='active' OR parent_form_token=?)
          AND ifnull(outcome,'') NOT IN ('superseded_by_transfer','superseded_by_progression','withdrawn','cancelled')
    """
    for row in connection.execute(
        f"""SELECT id,fully_executed_at FROM contracts
            WHERE student_id=? AND application_cycle_id IN ({cycle_scope})
              AND contract_status='FullyExecuted' AND fully_executed_at IS NOT NULL
              AND deleted_at IS NULL AND voided_at IS NULL AND superseded_by_contract_id IS NULL""",
        (student_id, student_id, token),
    ).fetchall():
        process_revenue_contract_completion(connection, row[0], actor_user_id, row[1])
    for row in connection.execute(
        f"""SELECT id FROM cycle_final_acceptances
            WHERE student_id=? AND application_cycle_id IN ({cycle_scope}) AND acceptance_status='active'""",
        (student_id, student_id, token),
    ).fetchall():
        process_revenue_final_acceptance(connection, row[0], actor_user_id, occurred_at)
    for row in connection.execute(
        f"""SELECT visa.id FROM visa_cases visa
            WHERE visa.student_id=? AND visa.application_cycle_id IN ({cycle_scope})
              AND visa.archived_at IS NULL AND EXISTS (
                 SELECT 1 FROM revenue_idempotency_receipts receipt
                 WHERE receipt.idempotency_key LIKE 'revenue-operational:visa:' || visa.id || ':%'
              )""",
        (student_id, student_id, token),
    ).fetchall():
        process_revenue_visa_change(connection, row[0], actor_user_id, occurred_at)
    record_parent_guardian_intake(connection, student_id, token, actor_user_id=actor_user_id, occurred_at=occurred_at)
