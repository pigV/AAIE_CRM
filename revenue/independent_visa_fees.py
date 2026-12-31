"""Visa-only charges and collections keyed by the authoritative Visa Case."""
from dataclasses import replace
from datetime import date

from revenue.client_fee_rules import AmbiguousFeeRule, DatabaseClientFeeRuleResolver, MissingFeeRule
from revenue.client_payments import ClientPaymentService
from revenue.money import apply_basis_points
from revenue.repository import RevenueRepository, canonical_json, new_uid
from revenue.visa_fee_policy import VISA_CATEGORY_LABELS, visa_fee_facts


VISA_FEE_VOID_COMMAND = 'independent_visa_fee_voided'
VISA_FEE_VOID_KEY_PREFIX = 'independent-visa-fee-void:'
EMBASSY_COLLECTION_COMMAND = 'independent_visa_embassy_collection_classified'
EMBASSY_COLLECTION_KEY_PREFIX = 'independent-visa-embassy-collection:'

NOT_VOIDED = f"""NOT EXISTS (
    SELECT 1 FROM revenue_idempotency_receipts voided
    WHERE voided.idempotency_key='{VISA_FEE_VOID_KEY_PREFIX}' || f.uid
      AND voided.command_type='{VISA_FEE_VOID_COMMAND}'
)"""


def available(connection):
    return bool(connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='revenue_independent_visa_fees'"
    ).fetchone())


def ensure_fee(connection, case_id, actor, occurred_at):
    from revenue.operational_integration import _active_after_cutover

    if not available(connection) or not _active_after_cutover(connection, occurred_at):
        return
    repo = RevenueRepository(connection, now=lambda: occurred_at)
    with repo.fee_write_transaction():
        case = connection.execute("""SELECT v.*,a.name FROM visa_cases v
            JOIN visa_applicants a ON a.id=v.applicant_id
            WHERE v.id=? AND v.student_id IS NULL AND v.application_cycle_id IS NULL
              AND v.archived_at IS NULL
              AND NOT EXISTS (SELECT 1 FROM revenue_fee_item_visa_links l
                  JOIN revenue_fee_items f ON f.id=l.fee_item_id
                  WHERE l.visa_case_id=v.id AND f.status<>'cancelled')""", (case_id,)).fetchone()
        if not case:
            return
        prior = connection.execute('SELECT * FROM revenue_independent_visa_fees WHERE visa_case_id=?',
                                   (case_id,)).fetchone()
        if prior:
            void_key = VISA_FEE_VOID_KEY_PREFIX + prior['uid']
            if connection.execute(
                'SELECT 1 FROM revenue_idempotency_receipts WHERE idempotency_key=? AND command_type=?',
                (void_key, VISA_FEE_VOID_COMMAND),
            ).fetchone():
                return
            return dict(prior)
        subclass = case['visa_subclass']
        if subclass not in VISA_CATEGORY_LABELS:
            return
        facts = visa_fee_facts(dict(case), education_stream='any', cycle_type='visa_only', existing_aaie=False)
        facts = replace(facts, independent_service=True)
        engagement = str(case['created_at'] or occurred_at)[:10]
        try:
            rule = DatabaseClientFeeRuleResolver(connection).resolve(facts, engagement)
        except (MissingFeeRule, AmbiguousFeeRule):
            return
        if not rule.net_cents or not rule.rule_uid:
            return

        def create():
            account = connection.execute("""INSERT INTO revenue_billing_accounts
                (uid,account_type,display_name,currency_code,status,created_by,created_at)
                VALUES(?,'individual',?,'AUD','active',?,?)""",
                (new_uid('visa-billing'), case['name'], actor, occurred_at)).lastrowid
            uid = new_uid('independent-visa-fee')
            connection.execute("""INSERT INTO revenue_independent_visa_fees
                (uid,visa_case_id,applicant_id,billing_account_id,subclass,net_cents,rule_json,created_by,created_at)
                VALUES(?,?,?,?,?,?,?,?,?)""",
                (uid, case_id, case['applicant_id'], account, subclass, rule.net_cents,
                 canonical_json(rule.snapshot()), actor, occurred_at))
            return dict(connection.execute('SELECT * FROM revenue_independent_visa_fees WHERE uid=?',
                                           (uid,)).fetchone())

        return repo.command(idempotency_key=f'independent-visa-fee:{case_id}',
                            command_type='independent_visa_fee_created', aggregate_type='independent_visa_fee',
                            payload={'visa_case_id': case_id, 'applicant_id': case['applicant_id'],
                                     'rule': rule.snapshot()}, actor_user_id=actor, operation=create)


def backfill_fees(connection, actor, occurred_at):
    from revenue.approved_visa_fees import _require_admin

    repo = RevenueRepository(connection)
    _require_admin(repo, actor)
    if not available(connection):
        raise ValueError('独立签证收费数据结构尚未启用')
    with repo.fee_write_transaction():
        case_ids = [row[0] for row in connection.execute("""SELECT v.id FROM visa_cases v
            WHERE v.applicant_id IS NOT NULL AND v.student_id IS NULL AND v.application_cycle_id IS NULL
              AND v.archived_at IS NULL AND NOT EXISTS
              (SELECT 1 FROM revenue_independent_visa_fees f WHERE f.visa_case_id=v.id)
            ORDER BY v.id""")]
        return {case_id: ensure_fee(connection, case_id, actor, occurred_at) for case_id in case_ids}


def directory_cases(connection, active_filter, query):
    if active_filter not in ('all', 'open', 'closed') or not available(connection):
        return []
    pattern = '%' + query.replace('!', '!!').replace('%', '!%').replace('_', '!_') + '%'
    from revenue.historical_receipts import available as historical_available
    approved_duplicate = ""
    if historical_available(connection):
        approved_duplicate = """ AND NOT EXISTS (
            SELECT 1 FROM revenue_independent_visa_allocations allocation
            JOIN revenue_historical_receipts h ON h.payment_id=allocation.payment_id AND h.status='confirmed'
            JOIN revenue_idempotency_receipts audit ON audit.aggregate_uid=h.uid
                 AND audit.command_type='historical_collection_linked_to_independent_receipt'
            WHERE allocation.fee_id=f.id AND h.service_kind='student_visa' AND h.visa_case_id IS NOT NULL
        )"""
    return [row[0] for row in connection.execute(f"""
        SELECT v.id FROM visa_cases v JOIN visa_applicants a ON a.id=v.applicant_id
        LEFT JOIN revenue_independent_visa_fees f ON f.visa_case_id=v.id AND f.applicant_id=a.id
        WHERE v.student_id IS NULL AND v.application_cycle_id IS NULL
          AND (v.archived_at IS NULL OR f.id IS NOT NULL)
          AND {NOT_VOIDED}
          AND (?='all' OR ?=CASE WHEN v.archived_at IS NULL THEN 'open' ELSE 'closed' END)
          AND (a.name LIKE ? ESCAPE '!' OR 'Visa Case #'||v.id LIKE ? ESCAPE '!')
        """ + approved_duplicate + " ORDER BY v.id DESC", (active_filter, active_filter, pattern, pattern))]


def directory_rows(connection, ids):
    if not ids:
        return []
    return [dict(uid=f"visa-{r['case_id']}", student_name=r['name'], student_id=None,
                 href=f"/revenue/visa-fees#visa-fee-{r['case_id']}",
                 classification='独立签证', business_type=f"{r['label']} · Visa Case #{r['case_id']}",
                 commission_status='不适用', status='已关闭' if r['archived_at'] else '进行中',
                 updated_at_display=str(r['updated_at'] or '')[:10],
                 visa_fee={key: r[key] for key in ('net_cents', 'outstanding_base_cents')})
            for r in fee_rows(connection, ids=ids)]


def embassy_collections(connection):
    """Read approved AUD components attached to the exact verified payment."""
    return {
        (row['fee_id'], row['payment_id']): row['embassy_cents']
        for row in connection.execute("""
            SELECT a.fee_id, a.payment_id, json_extract(change.result_json,'$.embassy_cents') AS embassy_cents
              FROM revenue_idempotency_receipts change
              JOIN revenue_independent_visa_fees f ON f.uid=change.aggregate_uid
              JOIN revenue_independent_visa_allocations a ON a.fee_id=f.id
              JOIN revenue_payments p ON p.id=a.payment_id
                   AND p.uid=json_extract(change.result_json,'$.payment_uid')
             WHERE change.command_type=? AND change.idempotency_key=?||f.uid
               AND p.status='confirmed' AND p.payment_direction='received' AND p.counterparty_kind='client'
               AND p.evidence_document_id=json_extract(change.result_json,'$.evidence_document_id')
               AND p.amount_cents=json_extract(change.result_json,'$.original_amount_cents')
               AND p.currency_code=json_extract(change.result_json,'$.original_currency')
               AND a.allocated_base_cents=json_extract(change.result_json,'$.allocated_base_cents')
               AND a.gst_cents=0 AND embassy_cents>0 AND embassy_cents<a.allocated_base_cents
        """, (EMBASSY_COLLECTION_COMMAND, EMBASSY_COLLECTION_KEY_PREFIX))
    }


def fee_rows(connection, *, ids=None):
    if not available(connection):
        return []
    if ids is not None and not ids:
        return []
    scope = ' AND v.id IN (' + ','.join('?' for _ in ids) + ')' if ids else ''
    rows = connection.execute(f"""SELECT v.id AS case_id,v.updated_at,v.visa_subclass,v.visa_type,v.status,v.archived_at,
        a.name,f.id AS fee_id,f.uid,b.net_cents,
        json_extract(f.rule_json,'$.milestone_code') AS milestone_code,
        COALESCE(b.received_cents,0) AS received_cents
        FROM visa_cases v JOIN visa_applicants a ON a.id=v.applicant_id
        LEFT JOIN revenue_independent_visa_fees f ON f.visa_case_id=v.id AND f.applicant_id=a.id
        LEFT JOIN revenue_independent_visa_fee_balances b ON b.fee_id=f.id
        WHERE v.student_id IS NULL AND v.application_cycle_id IS NULL AND (v.archived_at IS NULL OR f.id IS NOT NULL)
          AND {NOT_VOIDED}
        """ + scope + " ORDER BY v.id DESC", ids or ()).fetchall()
    embassy_by_fee = {fee_id: amount for (fee_id, _), amount in embassy_collections(connection).items()}
    result = []
    for record in rows:
        row = dict(record)
        subclass = row['visa_subclass'] or row['visa_type'] or '类别待核对'
        category = {'student-visa-renewal': '学生签证续签', 'guardian-590-renewal': '陪读签证续签'}.get(
            row['milestone_code'], VISA_CATEGORY_LABELS.get(subclass, '签证')
        )
        row['label'] = f'{subclass} {category}服务费'
        row['embassy_collection_cents'] = embassy_by_fee.get(row['fee_id'], 0)
        if row['embassy_collection_cents']:
            row['net_cents'] -= row['embassy_collection_cents']
            row['received_cents'] -= row['embassy_collection_cents']
        row['outstanding_base_cents'] = (row['net_cents'] - row['received_cents']
                                         if row['net_cents'] is not None else None)
        if ids is not None:  # The directory needs totals only, never receipt evidence.
            result.append(row)
            continue
        row['payments'] = [dict(payment) for payment in connection.execute("""SELECT p.received_date,
            p.amount_cents,p.currency_code,d.uid AS document_uid
            FROM revenue_independent_visa_allocations l JOIN revenue_independent_visa_fees f ON f.id=l.fee_id
            JOIN revenue_payments p ON p.id=l.payment_id AND p.status='confirmed'
            LEFT JOIN revenue_documents d ON d.id=p.evidence_document_id
            WHERE f.uid=? ORDER BY p.received_date DESC,p.id DESC""", (row['uid'],))]
        row['payments'].extend(dict(payment) for payment in connection.execute("""
            SELECT p.received_date,h.allocated_base_cents AS amount_cents,p.currency_code,
                   d.uid AS document_uid,p.amount_cents AS original_transfer_cents,
                   p.amount_cents-p.allocated_cents AS unallocated_transfer_cents
            FROM revenue_independent_visa_historical_allocations h
            JOIN revenue_independent_visa_fees f ON f.id=h.fee_id
            JOIN revenue_payments p ON p.id=h.payment_id AND p.status='confirmed'
            JOIN revenue_documents d ON d.id=p.evidence_document_id
            WHERE f.uid=? ORDER BY p.received_date DESC,p.id DESC""", (row['uid'],)))
        row['payments'].sort(key=lambda payment: payment['received_date'], reverse=True)
        result.append(row)
    return result


class IndependentVisaPayments(ClientPaymentService):
    def record_client_payment(self, *, fee_item_uid, payment_method_code, actual_currency_code,
                              actual_amount_cents, allocated_base_cents, received_date, external_reference,
                              evidence_document_uid, actor_user_id, actor_role, actor_has_revenue_access,
                              idempotency_key):
        self._require_operator(actor_role, actor_has_revenue_access)
        actual = self._positive_integer(actual_amount_cents, 'actual_amount_cents')
        base = self._positive_integer(allocated_base_cents, 'allocated_base_cents')
        if actual > 10**12 or base > 10**12:
            raise ValueError('收款金额超出允许范围')
        method_code = str(payment_method_code or '').strip()
        try:
            received = date.fromisoformat(received_date)
            if received.isoformat() != received_date or received > date.fromisoformat(self.repository.now()[:10]):
                raise ValueError
        except ValueError as exc:
            raise ValueError('收款日期无效或在未来') from exc
        payload = dict(fee_item_uid=fee_item_uid, payment_method_code=method_code,
                       actual_currency_code=actual_currency_code, actual_amount_cents=actual,
                       allocated_base_cents=base, received_date=received_date,
                       external_reference=external_reference, evidence_document_uid=evidence_document_uid)

        def operation():
            fee = self.connection.execute(f"""SELECT f.*,b.net_cents AS effective_net_cents,b.received_cents
                FROM revenue_independent_visa_fees f
                JOIN revenue_independent_visa_fee_balances b ON b.fee_id=f.id
                JOIN visa_cases v ON v.id=f.visa_case_id AND v.applicant_id=f.applicant_id
                WHERE f.uid=? AND v.student_id IS NULL AND v.application_cycle_id IS NULL
                  AND v.archived_at IS NULL AND v.visa_subclass=f.subclass
                  AND {NOT_VOIDED}""", (fee_item_uid,)).fetchone()
            if not fee:
                raise ValueError('独立签证收费归属已变更，请重新核对案件')
            if fee['received_cents'] + base > fee['effective_net_cents']:
                raise ValueError('本次收款分配金额不能超过当前未收金额')
            method = self._payment_method(method_code, received_date)
            gst = apply_basis_points(base, method['gst_rate_basis_points'])
            currency = self._validate_actual_payment(method_code, actual_currency_code, actual, base, gst)
            if not evidence_document_uid:
                raise ValueError('请选择付款凭证')
            document = self.repository.require_by_uid('revenue_documents', evidence_document_uid)
            if document['document_kind'] != 'client_payment_evidence' or document['mime_type'] not in {
                'application/pdf', 'image/png', 'image/jpeg'
            }:
                raise ValueError('付款凭证类型无效')
            if self.connection.execute('SELECT 1 FROM revenue_payments WHERE evidence_document_id=?',
                                       (document['id'],)).fetchone():
                raise ValueError('此凭证已用于一笔收款，请先核对已有记录')
            uid, now = new_uid('payment'), self.repository.now()
            payment_id = self.connection.execute("""INSERT INTO revenue_payments
                (uid,payment_direction,counterparty_kind,billing_account_id,payment_method_id,
                 external_reference,received_date,amount_cents,allocated_cents,currency_code,status,
                 evidence_document_id,confirmed_by,confirmed_at)
                VALUES(?,'received','client',?,?,?,?,?,0,?,'confirmed',?,?,?)""",
                (uid, fee['billing_account_id'], method['payment_method_id'], external_reference,
                 received_date, actual, currency, document['id'], actor_user_id, now)).lastrowid
            self.connection.execute("""INSERT INTO revenue_independent_visa_allocations
                (payment_id,fee_id,allocated_base_cents,gst_cents,payment_method_rule_version_id,created_by,created_at)
                VALUES(?,?,?,?,?,?,?)""", (payment_id, fee['id'], base, gst, method['rule_version_id'],
                                           actor_user_id, now))
            for source, cents, code, debit, credit in (
                ('client_payment_actual', actual, currency, 'Bank', 'ClientFundsReceived'),
                ('client_fee_base_settlement', base, 'AUD', 'ClientFundsAllocated', 'ClientFeeReceivable'),
            ):
                self._append_ledger_pair(source_uid=uid, source_kind=source, amount_cents=cents, currency_code=code,
                                         commercial_case_id=None, actor_user_id=actor_user_id,
                                         debit_account=debit, credit_account=credit)
            return {'uid': uid, 'visa_case_id': fee['visa_case_id'], 'fee_item_uid': fee_item_uid}

        with self.repository.fee_write_transaction():
            return self.repository.command(idempotency_key=idempotency_key,
                                           command_type='independent_visa_payment_recorded',
                                           aggregate_type='payment', payload=payload,
                                           actor_user_id=actor_user_id, operation=operation)
