"""Side-effect-free contract access decisions.

Contract access follows explicit capabilities instead of fixed role names so
approved derivative roles retain the contract access of their base role.
"""

import json


CONTRACT_MANAGE_PERMISSION = "contracts.manage"
CONTRACT_MODULE_KEYS = frozenset(
    {"student_contracts", "contract_management_center"}
)


def _json_string_set(raw_value):
    try:
        values = json.loads(raw_value or "[]")
    except (TypeError, ValueError):
        return frozenset()
    if not isinstance(values, list) or any(
        not isinstance(value, str) for value in values
    ):
        return frozenset()
    return frozenset(values)


def can_manage_contracts(user):
    if not user:
        return False
    permissions = _json_string_set(user.get("permissions_json"))
    return "*" in permissions or CONTRACT_MANAGE_PERMISSION in permissions


def can_access_contract_module(user, module_key):
    if module_key not in CONTRACT_MODULE_KEYS or not can_manage_contracts(user):
        return False
    permissions = _json_string_set(user.get("permissions_json"))
    if "*" in permissions:
        return True
    modules = _json_string_set(user.get("module_permissions_json"))
    return module_key in modules


def parent_contract_closed(conn, contract_id):
    """Evaluate parent access only. Never change signed archives or the student's workflow."""
    from student_lifecycle.transfer_state import pending_transfer_was_withdrawn

    cursor = conn.execute("SELECT * FROM contracts WHERE id=?", (contract_id,))
    row = cursor.fetchone()
    if row is None:
        return True
    contract = dict(zip((col[0] for col in cursor.description), row))
    sid = contract.get("student_id")
    if not sid:
        return False
    transfer = contract.get("contract_type") == "TransferApplicationContract"
    if transfer and pending_transfer_was_withdrawn(conn, contract_id):
        return True
    tables = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name IN "
        "('application_cycles','visa_case_confirmed_decisions','visa_result_status_current')"
    )}
    if "application_cycles" not in tables:
        return False  # Pre-workflow standalone installations.
    cycle_id = contract.get("application_cycle_id")
    if not cycle_id:
        # Pending transfers can be prepared during an unrelated school application.
        # Only infer a legacy contract's owner from a unique time interval.
        if transfer or not contract.get("generated_at"):
            return False
        candidates = conn.execute(
            """SELECT id FROM application_cycles WHERE student_id=?
               AND julianday(?) BETWEEN julianday(opened_at)
                   AND CASE WHEN status='active' THEN 1e10 ELSE julianday(closed_at) END
               LIMIT 2""", (sid, contract["generated_at"])
        ).fetchall()
        if len(candidates) != 1:
            return False
        cycle_id = candidates[0][0]
    if conn.execute(
        """SELECT 1 FROM application_cycles WHERE id=? AND student_id=?
           AND status='closed' AND outcome IN ('withdrawn','granted','refused')""",
        (cycle_id, sid),
    ).fetchone():
        return True
    # A confirmed guardian letter need not close the student's own workflow.
    if "visa_case_confirmed_decisions" in tables and conn.execute(
        """SELECT 1 FROM visa_cases v JOIN visa_case_confirmed_decisions d ON d.visa_case_id=v.id
           WHERE v.application_cycle_id=? AND v.student_id=?
             AND d.decision_type IN ('grant','refusal') AND d.confirmed_by IS NOT NULL
             AND coalesce(d.confirmed_at,'')<>'' LIMIT 1""", (cycle_id, sid)
    ).fetchone():
        return True
    if "visa_result_status_current" in tables:
        from visa_business_state import audited_legacy_manual_grant
        for (case_id,) in conn.execute(
            """SELECT v.id FROM visa_cases v JOIN visa_result_status_current r ON r.visa_case_id=v.id
               WHERE v.application_cycle_id=? AND v.student_id=? AND r.authority='manual'
                 AND r.effective_result='Granted'""", (cycle_id, sid)
        ):
            if audited_legacy_manual_grant(conn, dict(id=case_id, student_id=sid, application_cycle_id=cycle_id)):
                return True
    return False
