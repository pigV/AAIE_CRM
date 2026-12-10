"""Central Revenue authorization and legacy HE cutover boundary."""

from __future__ import annotations

import json
import sqlite3


REVENUE_MODULE_KEY = "revenue_commission"
HISTORICAL_RECEIPT_MANAGER_ROLES = frozenset({"Manager", "Manager + Student Cases"})
SCHOOL_COMMISSION_CONTRACT_ACTIONS = frozenset({
    "contracts/school/bind",
    "contracts/school/register",
    "contracts/school/mail-recipient",
    "contracts/school/configurable-draft",
    "contracts/school/configurable-analyze",
    "contracts/school/configurable-review",
    "contracts/school/configurable-preview",
    "contracts/school/configurable-activate",
    "contracts/school/stage",
    "contracts/school/upload",
    "contracts/school/preview",
    "contracts/school/activate",
    "contracts/school/toorak-draft",
    "contracts/school/toorak-preview",
    "contracts/school/toorak-analyze",
    "contracts/school/toorak-review",
    "contracts/school/toorak-activate",
    "toorak-forecast/preview",
    "toorak-forecast/save",
    "school-claim-candidates",
    "toorak-claim/evidence",
    "toorak-claim/preview",
    "toorak-claim/issue",
    "toorak-claim/invoice",
    "toorak-settlement/delivery",
    "toorak-settlement/payment",
    "toorak-settlement/reconcile",
})
REVENUE_ADMIN_ACTIONS = SCHOOL_COMMISSION_CONTRACT_ACTIONS | frozenset({
    "contracts/extraction/review",
    "contracts/activate",
    "historical/save",
    "historical/confirm",
    "historical/cancel",
    "historical/evidence",
    "billing/correct-service-fee",
    "financial/refund",
    "financial/clawback",
})


def is_revenue_admin(user: dict | None) -> bool:
    return bool(user and str(user.get("role_name") or "") == "Admin")


def can_access_revenue(user: dict | None) -> bool:
    """Read the formal module grants loaded by current_user for this request."""
    if not user or user.get("role_name") == "Parent":
        return False
    if is_revenue_admin(user):
        return True
    try:
        grants = json.loads(user.get("module_permissions_json") or "[]")
    except (TypeError, ValueError):
        return False
    return isinstance(grants, list) and REVENUE_MODULE_KEY in grants


def can_operate_revenue(actor_role: str, actor_has_revenue_access: bool = False) -> bool:
    """Consume a server-verified grant at the internal operational boundary."""
    return actor_role != "Parent" and (
        actor_role == "Admin" or actor_has_revenue_access is True
    )


def can_perform_revenue_action(user: dict | None, action_name: str) -> bool:
    """Authorize an exposed Revenue action without weakening Admin controls."""
    if not can_access_revenue(user):
        return False
    if action_name in {"historical/save", "historical/confirm", "historical/evidence"}:
        return is_revenue_admin(user) or user.get("role_name") in HISTORICAL_RECEIPT_MANAGER_ROLES
    return action_name not in REVENUE_ADMIN_ACTIONS or is_revenue_admin(user)


def legacy_he_writes_closed(connection: sqlite3.Connection) -> bool:
    table = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='revenue_module_state'"
    ).fetchone()
    if table is None:
        return False
    row = connection.execute(
        "SELECT status,cutover_at FROM revenue_module_state WHERE id=1"
    ).fetchone()
    return bool(row and str(row[0]) in {"active", "read_only"})
