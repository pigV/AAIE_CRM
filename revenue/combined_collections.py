"""Post the remaining fragment of a verified CNY client transfer."""

from datetime import date

from revenue.client_payments import CLIENT_PAYMENT_METHODS, ClientPaymentService
from revenue.repository import new_uid


def record_combined_collection(
    client_payments: ClientPaymentService,
    *,
    source_payment_uid: str,
    fee_item_uid: str,
    total_cents: int,
    allocated_base_cents: int,
    transaction_reference: str | None,
    actor_user_id: int,
    actor_role: str,
    actor_has_revenue_access: bool,
    idempotency_key: str,
    scoped_case_uid: str,
) -> dict:
    """Append the difference to the exact Guardian 590 Fee Item."""
    client_payments._require_operator(actor_role, actor_has_revenue_access)
    client_payments._positive_integer(total_cents, "total_cents")
    client_payments._positive_integer(allocated_base_cents, "allocated_base_cents")
    if max(total_cents, allocated_base_cents) > 2**63 - 1:
        raise ValueError("金额超出可登记范围。")
    requested_reference = str(transaction_reference or "").strip() or None
    case_uid = str(scoped_case_uid or "").strip()
    if not case_uid:
        raise ValueError("请从对应财务案件登记合并收款。")
    repository = client_payments.repository
    connection = repository.connection
    payload = {
        "source_payment_uid": source_payment_uid,
        "fee_item_uid": fee_item_uid,
        "gross_original_cents": total_cents,
        "allocated_base_cents": allocated_base_cents,
        "transaction_reference": requested_reference,
        "commercial_case_uid": case_uid,
    }

    def operation():
        source = connection.execute(
            """SELECT p.*, f.id AS source_fee_id,
                      f.commercial_case_id, d.uid AS evidence_uid, d.sha256 AS evidence_sha256, m.method_code
                 FROM revenue_payments p
                 JOIN revenue_client_payment_allocations a ON a.payment_id=p.id
                 JOIN revenue_fee_items f ON f.id=a.fee_item_id AND f.billing_account_id=p.billing_account_id
                 JOIN revenue_commercial_cases c ON c.id=f.commercial_case_id AND c.student_id=f.student_id
                 JOIN revenue_payment_methods m ON m.id=p.payment_method_id
                 JOIN revenue_documents d ON d.id=p.evidence_document_id
                WHERE p.uid=? AND c.uid=? AND p.payment_direction='received'
                  AND p.counterparty_kind='client' AND p.status='confirmed' AND p.currency_code='CNY'
                  AND a.method_code_snapshot=m.method_code AND a.gst_cents=0
                  AND d.document_kind='client_payment_evidence'
                  AND d.mime_type IN ('application/pdf','image/png','image/jpeg')
                  AND d.size_bytes>0""",
            (source_payment_uid, case_uid),
        ).fetchone()
        if not source or CLIENT_PAYMENT_METHODS.get(source["method_code"], (None,))[0] != "CNY":
            raise ValueError("请选择本财务案件下有有效凭证的已确认人民币收款。")
        received_date = source["received_date"]
        try:
            normalized_date = date.fromisoformat(received_date).isoformat()
        except (TypeError, ValueError) as error:
            raise ValueError("原收款日期无效，请先核对。") from error
        if normalized_date != received_date:
            raise ValueError("原收款日期无效，请先核对。")
        destination = client_payments._fee_context(fee_item_uid)
        if (
            destination["milestone_code"] != "guardian-590"
            or destination["id"] == source["source_fee_id"]
            or destination["commercial_case_id"] != source["commercial_case_id"]
            or destination["billing_account_id"] != source["billing_account_id"]
        ):
            raise ValueError("合并收款须分配给同一财务案件和结算账户下另一项590陪读签证收费。")
        if connection.execute(
            """SELECT 1 FROM revenue_refunds
                WHERE payment_uid=? AND status IN ('requested','approved','paid')
                UNION ALL
               SELECT 1 FROM revenue_ledger_entries
                WHERE source_uid=? AND event_type IN ('refund','reversal')""",
            (source_payment_uid, source_payment_uid),
        ).fetchone():
            raise ValueError("原收款已有退款或冲销记录，请先交财务核对。")

        source_reference = str(source["external_reference"] or "").strip() or None
        if source_reference and requested_reference and not connection.execute(
            "SELECT ? = ? COLLATE NOCASE", (source_reference, requested_reference)
        ).fetchone()[0]:
            raise ValueError("填写的流水号与原收款流水号不一致。")
        reference = source_reference or requested_reference
        if connection.execute(
            """SELECT 1 FROM revenue_combined_collections
                WHERE source_payment_id=? OR supplementary_payment_id=? OR transaction_reference=?
                UNION ALL
               SELECT 1 FROM revenue_payments other
                 LEFT JOIN revenue_documents other_proof ON other_proof.id=other.evidence_document_id
                WHERE other.id<>? AND other.counterparty_kind='client' AND other.payment_direction='received'
                  AND (other_proof.sha256=? OR trim(other.external_reference)=? COLLATE NOCASE)""",
            (
                source["id"], source["id"], reference, source["id"],
                source["evidence_sha256"], reference,
            ),
        ).fetchone():
            raise ValueError("原收款、付款凭证或流水号已有登记，请核对现有收款记录。")
        difference = total_cents - source["amount_cents"]
        if difference <= 0:
            raise ValueError("确认的原始转账总额须大于已登记的人民币金额。")

        group_uid = new_uid("combined-collection")
        supplement = client_payments.record_client_payment(
            fee_item_uid=fee_item_uid,
            payment_method_code=source["method_code"],
            actual_currency_code=source["currency_code"],
            actual_amount_cents=difference,
            allocated_base_cents=allocated_base_cents,
            received_date=received_date,
            external_reference=reference,
            evidence_document_uid=source["evidence_uid"],
            actor_user_id=actor_user_id,
            actor_role=actor_role,
            actor_has_revenue_access=actor_has_revenue_access,
            idempotency_key=f"{group_uid}:supplement",
        )
        connection.execute(
            """INSERT INTO revenue_combined_collections
                 (uid,source_payment_id,supplementary_payment_id,gross_original_cents,
                  transaction_reference,confirmed_by,created_at)
               VALUES(?,?,?,?,?,?,?)""",
            (
                group_uid, source["id"], supplement["payment"]["id"], total_cents,
                reference, actor_user_id, repository.now(),
            ),
        )
        return {
            "uid": group_uid,
            "combined_collection": repository.require_by_uid("revenue_combined_collections", group_uid),
            "supplementary_payment": supplement,
        }

    with repository.fee_write_transaction():
        return repository.command(
            idempotency_key=idempotency_key,
            command_type="client_combined_collection_recorded",
            aggregate_type="combined_collection",
            payload=payload,
            actor_user_id=actor_user_id,
            operation=operation,
        )
