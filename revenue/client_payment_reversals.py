"""Audited correction of a mistaken, unreceipted client collection."""

from revenue.repository import new_uid


def reverse_unreceipted_client_payment(
    repository, *, payment_uid, fee_item_uid, student_id, expected_currency,
    expected_amount_cents, expected_base_cents, actor_user_id, actor_role, reason,
    idempotency_key,
):
    if actor_role != "Admin":
        raise PermissionError("仅管理员可冲销误录收款。")
    reason = str(reason or "").strip()
    if not reason or min(expected_amount_cents, expected_base_cents) <= 0:
        raise ValueError("请提供原收款、基础费金额和冲销原因。")

    connection = repository.connection
    payload = dict(payment_uid=payment_uid, fee_item_uid=fee_item_uid, student_id=student_id,
                   currency=expected_currency, amount_cents=expected_amount_cents,
                   base_cents=expected_base_cents, reason=reason)

    def operation():
        payment = repository.require_by_uid("revenue_payments", payment_uid)
        fee = repository.require_by_uid("revenue_fee_items", fee_item_uid)
        case = connection.execute(
            "SELECT * FROM revenue_commercial_cases WHERE id=?", (fee["commercial_case_id"],)
        ).fetchone()
        allocations = connection.execute(
            """SELECT fee_item_id,allocated_base_cents,gst_cents
                 FROM revenue_client_payment_allocations WHERE payment_id=?""",
            (payment["id"],),
        ).fetchall()
        if (
            payment["status"] != "confirmed" or payment["payment_direction"] != "received"
            or payment["counterparty_kind"] != "client" or payment["allocated_cents"] != 0
            or payment["currency_code"] != expected_currency
            or payment["amount_cents"] != expected_amount_cents
            or not case or case["student_id"] != student_id or fee["student_id"] != student_id
            or fee["billing_account_id"] != payment["billing_account_id"]
            or [tuple(row) for row in allocations] != [(fee["id"], expected_base_cents, 0)]
        ):
            raise ValueError("收款、收费归属或金额已变化，请重新核对。")

        if connection.execute(
            """SELECT 1 FROM revenue_receipts WHERE payment_id=?
                UNION ALL SELECT 1 FROM revenue_payment_allocations WHERE payment_id=?
                UNION ALL SELECT 1 FROM revenue_refunds WHERE payment_uid=? AND status!='cancelled'""",
            (payment["id"], payment["id"], payment_uid),
        ).fetchone():
            raise ValueError("已有收据、其他分配或退款，须另行核对。")
        if connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='revenue_combined_collections'"
        ).fetchone() and connection.execute(
            "SELECT 1 FROM revenue_combined_collections WHERE source_payment_id=? OR supplementary_payment_id=?",
            (payment["id"], payment["id"]),
        ).fetchone():
            raise ValueError("该收款属于合并到账，须另行核对。")

        entries = connection.execute(
            """SELECT source_kind,account_code,currency_code,debit_cents,credit_cents,
                      commercial_case_id,event_type
                 FROM revenue_ledger_entries WHERE source_uid=?""", (payment_uid,),
        ).fetchall()
        expected_entries = {
            ("client_payment_actual", "Bank", expected_currency, expected_amount_cents, 0),
            ("client_payment_actual", "ClientFundsReceived", expected_currency, 0, expected_amount_cents),
            ("client_fee_base_settlement", "ClientFundsAllocated", "AUD", expected_base_cents, 0),
            ("client_fee_base_settlement", "ClientFeeReceivable", "AUD", 0, expected_base_cents),
        }
        if len(entries) != len(expected_entries) or {tuple(row) for row in entries} != {
            (*entry, case["id"], "received") for entry in expected_entries
        }:
            raise ValueError("原始收款分录不完整或已冲销，请重新核对。")

        now = repository.now()
        connection.executemany(
            """INSERT INTO revenue_ledger_entries(
                 uid,account_code,event_type,source_kind,source_uid,commercial_case_id,
                 debit_cents,credit_cents,currency_code,occurred_at,created_by
               ) VALUES(?,?,'reversal','client_payment_reversal',?,?,?,?,?,?,?)""",
            [(new_uid("ledger"), row["account_code"], payment_uid, case["id"],
              row["credit_cents"], row["debit_cents"], row["currency_code"], now, actor_user_id)
             for row in entries],
        )
        connection.execute("UPDATE revenue_payments SET status='reversed' WHERE id=?", (payment["id"],))
        return {"uid": payment_uid, **payload, "before_status": "confirmed", "status": "reversed"}

    with repository.fee_write_transaction():
        return repository.command(
            idempotency_key=idempotency_key, command_type="client_payment_reversed",
            aggregate_type="payment", payload=payload, actor_user_id=actor_user_id, operation=operation,
        )
