"""Administrator-approved corrections and historical AUD transfers for independent Visa cases."""
from datetime import date

from revenue.approved_visa_fees import _require_admin
from revenue.client_payments import ClientPaymentService
from revenue.independent_visa_fees import (
    EMBASSY_COLLECTION_COMMAND, EMBASSY_COLLECTION_KEY_PREFIX,
    NOT_VOIDED, VISA_FEE_VOID_COMMAND, VISA_FEE_VOID_KEY_PREFIX,
)
from revenue.repository import new_uid


def _fee(connection, case_id):
    return connection.execute(f'''SELECT f.id,f.uid,b.net_cents,b.received_cents
        FROM revenue_independent_visa_fees f
        JOIN revenue_independent_visa_fee_balances b ON b.fee_id=f.id
        JOIN visa_cases v ON v.id=f.visa_case_id AND v.applicant_id=f.applicant_id AND v.visa_subclass=f.subclass
        WHERE v.id=? AND v.student_id IS NULL AND v.application_cycle_id IS NULL
          AND v.archived_at IS NULL AND {NOT_VOIDED}''',
        (case_id,)).fetchone()


def correct_fee(repo, *, actor, case_id, expected_cents, new_cents, reason, idempotency_key):
    reason = str(reason or '').strip()
    if not reason or type(new_cents) is not int or type(expected_cents) is not int or not 0 < new_cents <= 10**12:
        raise ValueError('请提供收费更正金额和依据')
    c = repo.connection
    payload = dict(case_id=case_id, expected_cents=expected_cents, new_cents=new_cents, reason=reason)

    def operation():
        fee = _fee(c, case_id)
        if not fee or fee['net_cents'] != expected_cents or new_cents == expected_cents or new_cents < fee['received_cents']:
            raise ValueError('收费金额、归属或已收金额已变化，请重新核对')
        c.execute('''INSERT INTO revenue_independent_visa_fee_corrections
            (fee_id,previous_net_cents,net_cents,reason,created_by,created_at) VALUES(?,?,?,?,?,?)''',
            (fee['id'], expected_cents, new_cents, reason, actor, repo.now()))
        return dict(payload, uid=fee['uid'])

    with repo.fee_write_transaction():
        _require_admin(repo, actor)
        return repo.command(idempotency_key=idempotency_key, command_type='independent_visa_fee_corrected',
                            aggregate_type='independent_visa_fee', payload=payload, actor_user_id=actor,
                            operation=operation)


def classify_embassy_collection(repo, *, actor, case_id, fee_uid, payment_uid,
                                service_cents, embassy_cents, original_currency,
                                original_amount_cents, evidence_document_id, reason):
    """Classify a verified receipt using the existing append-only command receipts."""
    reason = str(reason or '').strip()
    if (not fee_uid or not payment_uid or not reason or original_currency not in ('AUD', 'CNY')
            or any(type(value) is not int or value <= 0
                   for value in (case_id, service_cents, embassy_cents, original_amount_cents, evidence_document_id))):
        raise ValueError('请提供已核实的服务费、使馆代收、原收款与凭证。')
    total = service_cents + embassy_cents
    request = dict(case_id=case_id, fee_uid=fee_uid, payment_uid=payment_uid,
                   service_cents=service_cents, embassy_cents=embassy_cents,
                   original_currency=original_currency, original_amount_cents=original_amount_cents,
                   evidence_document_id=evidence_document_id, reason=reason)
    connection = repo.connection

    def operation():
        fee = _fee(connection, case_id)
        if not fee or (fee['uid'], fee['net_cents'], fee['received_cents']) != (fee_uid, total, total):
            raise ValueError('签证收费归属或已收总额已变化，请重新核对。')
        receipt = connection.execute("""
            SELECT a.allocated_base_cents,a.gst_cents,p.currency_code,p.amount_cents,p.evidence_document_id
              FROM revenue_independent_visa_allocations a
              JOIN revenue_payments p ON p.id=a.payment_id
              JOIN revenue_documents proof ON proof.id=p.evidence_document_id
             WHERE a.fee_id=? AND p.uid=? AND p.status='confirmed' AND p.payment_direction='received'
               AND p.counterparty_kind='client' AND proof.document_kind='client_payment_evidence'
               AND NOT EXISTS (SELECT 1 FROM revenue_refunds r WHERE r.payment_uid=p.uid AND r.status='paid')
        """, (fee['id'], payment_uid)).fetchone()
        if receipt is None or tuple(receipt) != (total, 0, original_currency, original_amount_cents, evidence_document_id):
            raise ValueError('原收款、分配金额或凭证已变化，请重新核对。')
        return dict(request, uid=fee_uid, allocated_base_cents=total)

    with repo.fee_write_transaction():
        _require_admin(repo, actor)
        return repo.command(idempotency_key=EMBASSY_COLLECTION_KEY_PREFIX + fee_uid,
                            command_type=EMBASSY_COLLECTION_COMMAND, aggregate_type='independent_visa_fee',
                            payload=request, actor_user_id=actor, operation=operation)


def void_archived_unpaid_fee(repo, *, actor, case_id, fee_uid, expected_cents, reason):
    """Withdraw a confirmed erroneous charge and preserve its original case and fee."""
    reason = str(reason or '').strip()
    if not fee_uid or not reason or type(expected_cents) is not int or expected_cents <= 0:
        raise ValueError('请提供要作废的独立签证收费、金额和依据')
    c = repo.connection
    payload = dict(case_id=case_id, fee_uid=fee_uid, expected_cents=expected_cents, reason=reason)

    def operation():
        fee = c.execute('''SELECT f.id,b.net_cents
            FROM revenue_independent_visa_fees f
            JOIN revenue_independent_visa_fee_balances b ON b.fee_id=f.id
            JOIN visa_cases v ON v.id=f.visa_case_id AND v.applicant_id=f.applicant_id
                AND v.visa_subclass=f.subclass
            WHERE v.id=? AND f.uid=? AND v.student_id IS NULL AND v.application_cycle_id IS NULL
              AND v.archived_at IS NOT NULL
              AND NOT EXISTS (SELECT 1 FROM revenue_independent_visa_allocations a WHERE a.fee_id=f.id)
              AND NOT EXISTS (SELECT 1 FROM revenue_independent_visa_historical_allocations a
                              WHERE a.fee_id=f.id)''', (case_id, fee_uid)).fetchone()
        if not fee or fee['net_cents'] != expected_cents:
            raise ValueError('案件归属、归档状态、收费金额或收款已变化，请重新核对')
        return dict(payload, uid=fee_uid, status='voided')

    with repo.fee_write_transaction():
        _require_admin(repo, actor)
        return repo.command(idempotency_key=VISA_FEE_VOID_KEY_PREFIX + fee_uid,
                            command_type=VISA_FEE_VOID_COMMAND, aggregate_type='independent_visa_fee',
                            payload=payload, actor_user_id=actor, operation=operation)


def record_historical_transfer(repo, *, actor, primary_case_id, allocations, total_cents, received_date,
                               reference, document_uid, idempotency_key):
    """Record the bank transfer once and distribute explicitly approved amounts across related cases."""
    reference = str(reference or '').strip()
    if (type(total_cents) is not int or not 0 < total_cents <= 10**12 or not reference
            or len(reference) > 120 or not allocations or primary_case_id not in allocations
            or any(type(case_id) is not int or type(cents) is not int or cents <= 0
                   for case_id, cents in allocations.items())):
        raise ValueError('请提供已核实的到账金额、原始流水和案件分配')
    allocated_cents = sum(allocations.values())
    if allocated_cents > total_cents:
        raise ValueError('分配总额不能超过实际到账')
    try:
        paid_on = date.fromisoformat(received_date)
        if paid_on.isoformat() != received_date or paid_on > date.fromisoformat(repo.now()[:10]):
            raise ValueError
    except (TypeError, ValueError) as error:
        raise ValueError('历史收款日期无效') from error
    c = repo.connection
    items = [[case_id, amount] for case_id, amount in sorted(allocations.items())]
    payload = dict(primary_case_id=primary_case_id, allocations=items, total_cents=total_cents,
                   received_date=received_date, reference=reference, document_uid=document_uid)

    def operation():
        method = c.execute('''SELECT m.id, MIN(r.effective_from) AS first_effective_date
            FROM revenue_payment_methods m JOIN revenue_payment_method_rule_versions r ON r.payment_method_id=m.id
            WHERE m.method_code='au_personal_account' AND m.status='active'
            GROUP BY m.id''').fetchone()
        if not method or received_date >= method['first_effective_date']:
            raise ValueError('此入口仅用于财务规则生效前的澳币对私收款')
        proof = repo.require_by_uid('revenue_documents', document_uid)
        if (proof['document_kind'] != 'client_payment_evidence' or proof['size_bytes'] <= 0
                or proof['mime_type'] not in ('application/pdf', 'image/png', 'image/jpeg')):
            raise ValueError('请选择有效的原始转账凭证')
        if c.execute('''SELECT 1 FROM revenue_payments p LEFT JOIN revenue_documents d ON d.id=p.evidence_document_id
            WHERE p.payment_direction='received' AND p.counterparty_kind='client'
              AND (trim(p.external_reference)=? COLLATE NOCASE OR d.sha256=?)''', (reference, proof['sha256'])).fetchone():
            raise ValueError('此转账流水或凭证已登记，请先核对')

        fees = []
        for case_id, cents in items:
            fee = _fee(c, case_id)
            if not fee or cents > fee['net_cents'] - fee['received_cents']:
                raise ValueError('案件收费归属有误或分配超过未收金额')
            if case_id != primary_case_id and not c.execute('''SELECT 1 FROM visa_case_related_cases
                WHERE (visa_case_id=? AND related_visa_case_id=?) OR (visa_case_id=? AND related_visa_case_id=?)''',
                (primary_case_id, case_id, case_id, primary_case_id)).fetchone():
                raise ValueError('历史收款只能分配至已确认关联的签证案件')
            fees.append((fee['id'], cents))

        uid, now = new_uid('historical-visa-payment'), repo.now()
        payment_id = c.execute('''INSERT INTO revenue_payments
            (uid,payment_direction,counterparty_kind,payment_method_id,external_reference,received_date,
             amount_cents,allocated_cents,currency_code,status,evidence_document_id,confirmed_by,confirmed_at)
            VALUES(?,'received','client',?,?,?,?,?,'AUD','confirmed',?,?,?)''',
            (uid, method['id'], reference, received_date, total_cents, allocated_cents, proof['id'], actor, now)).lastrowid
        c.executemany('''INSERT INTO revenue_independent_visa_historical_allocations
            (payment_id,fee_id,allocated_base_cents,created_by,created_at) VALUES(?,?,?,?,?)''',
            [(payment_id, fee_id, cents, actor, now) for fee_id, cents in fees])
        ledger = ClientPaymentService(repo)
        ledger._append_ledger_pair(source_uid=uid, source_kind='historical_visa_payment', amount_cents=total_cents,
            currency_code='AUD', commercial_case_id=None, actor_user_id=actor,
            debit_account='Bank', credit_account='HistoricalClientFunds', occurred_at=received_date)
        ledger._append_ledger_pair(source_uid=uid, source_kind='historical_visa_fee_settlement', amount_cents=allocated_cents,
            currency_code='AUD', commercial_case_id=None, actor_user_id=actor,
            debit_account='HistoricalClientFunds', credit_account='ClientFeeReceivable')
        return dict(payload, uid=uid, allocated_cents=allocated_cents,
                    unallocated_cents=total_cents-allocated_cents)

    with repo.fee_write_transaction():
        _require_admin(repo, actor)
        return repo.command(idempotency_key=idempotency_key, command_type='independent_visa_historical_transfer_recorded',
                            aggregate_type='payment', payload=payload, actor_user_id=actor, operation=operation)
