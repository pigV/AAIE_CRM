"""Audited correction of a legacy client invoice and its original-currency settlement."""
from revenue.repository import new_uid


def effective_client_base(alias):
    """Base allocation plus any approved non-cash adjustment to its AUD value."""
    return f"""({alias}.allocated_base_cents + COALESCE((
       SELECT SUM(entry.debit_cents-entry.credit_cents) FROM revenue_ledger_entries entry
        WHERE entry.commercial_case_id=(SELECT f.commercial_case_id FROM revenue_fee_items f
                                                         WHERE f.id={alias}.fee_item_id)
          AND entry.source_uid={alias}.uid AND entry.source_kind='client_collection_base_correction'
          AND entry.account_code='ClientFundsAllocated' AND entry.currency_code='AUD'
    ),0))"""


def correct_legacy_collection(repo, *, student_id, cycle_id, actor, invoice_uid,
                              extra_payment_uid, original_payment_uid, original_cents,
                              final_base_cents, extra_cents, reason, idempotency_key):
    """Retain the actual CNY collection and reverse the obsolete invoice and AUD entry."""
    from revenue.approved_visa_fees import _authorize
    from revenue.services import RevenueService

    if not reason.strip() or min(extra_cents, original_cents, final_base_cents-extra_cents) <= 0:
        raise ValueError('请提供收款更正的完整依据与金额')
    c = repo.connection
    request = dict(student_id=student_id, cycle_id=cycle_id, invoice_uid=invoice_uid,
                   extra_payment_uid=extra_payment_uid, original_payment_uid=original_payment_uid,
                   original_cents=original_cents, final_base_cents=final_base_cents,
                   extra_cents=extra_cents, reason=reason)

    def operation():
        invoice = repo.require_by_uid('revenue_invoices', invoice_uid)
        extra = repo.require_by_uid('revenue_payments', extra_payment_uid)
        original = repo.require_by_uid('revenue_payments', original_payment_uid)
        case = c.execute('SELECT * FROM revenue_commercial_cases WHERE id=?',
                         (invoice['commercial_case_id'],)).fetchone()
        if (not case or (case['student_id'], case['application_cycle_id']) != (student_id, cycle_id)
                or (invoice['document_kind'], invoice['status'], invoice['currency_code'],
                    invoice['net_cents'], invoice['gst_cents'], invoice['document_id'])
                != ('client_invoice', 'issued', 'AUD', final_base_cents, 0, None)
                or c.execute('SELECT 1 FROM revenue_invoices WHERE correction_of_invoice_id=?',
                             (invoice['id'],)).fetchone()):
            raise ValueError('历史发票状态或归属变化，须重新核对')
        lines = c.execute('SELECT * FROM revenue_invoice_lines WHERE invoice_id=?',
                          (invoice['id'],)).fetchall()
        if len(lines) != 1 or (lines[0]['source_kind'], lines[0]['student_id'],
                               lines[0]['net_cents'], lines[0]['gst_cents']) != (
                                   'fee_item', student_id, final_base_cents, 0):
            raise ValueError('历史发票收费明细变化')
        line = lines[0]
        fee = repo.require_by_uid('revenue_fee_items', line['source_uid'])
        if (fee['commercial_case_id'], fee['billing_account_id'], fee['net_cents'],
                fee['gst_cents'], fee['status']) != (
                    case['id'], invoice['billing_account_id'], final_base_cents, 0, 'invoiced'):
            raise ValueError('原收费不符合更正条件')
        for payment, currency, amount, allocated in (
            (extra, 'AUD', extra_cents, extra_cents), (original, 'CNY', original_cents, 0),
        ):
            if (payment['payment_direction'], payment['counterparty_kind'], payment['status'],
                    payment['currency_code'], payment['amount_cents'], payment['allocated_cents'],
                    payment['billing_account_id']) != (
                    'received', 'client', 'confirmed', currency, amount, allocated,
                    fee['billing_account_id']):
                raise ValueError('收款归属、原币或原金额变化')
            if c.execute("""SELECT 1 FROM revenue_receipts WHERE payment_id=?
                      UNION ALL SELECT 1 FROM revenue_refunds WHERE payment_uid=?
                      UNION ALL SELECT 1 FROM revenue_combined_collections
                        WHERE source_payment_id=? OR supplementary_payment_id=?""",
                         (payment['id'], payment['uid'], payment['id'], payment['id'])).fetchone():
                raise ValueError('收款已有收据、退款或合并到账')
        if extra['evidence_document_id'] is not None or original['evidence_document_id'] is None:
            raise ValueError('原付款凭证状态已变化')
        legacy = c.execute("""SELECT payment_id,invoice_line_id,allocated_cents FROM revenue_payment_allocations
               WHERE payment_id IN (?,?) OR invoice_line_id=?""",
                           (extra['id'], original['id'], line['id'])).fetchall()
        allocations = c.execute(f"""SELECT a.*,p.status,{effective_client_base('a')} AS effective_base
               FROM revenue_client_payment_allocations a JOIN revenue_payments p ON p.id=a.payment_id
               WHERE a.payment_id IN (?,?) OR (a.fee_item_id=? AND p.status='confirmed')""",
                                (extra['id'], original['id'], fee['id'])).fetchall()
        if ([tuple(row) for row in legacy] != [(extra['id'], line['id'], extra_cents)]
                or len(allocations) != 1):
            raise ValueError('收款分配变化，须重新核对')
        allocation = allocations[0]
        if (allocation['payment_id'], allocation['fee_item_id'], allocation['effective_base'],
                allocation['gst_cents']) != (original['id'], fee['id'], final_base_cents-extra_cents, 0):
            raise ValueError('原人民币收款的基础费分配变化')
        now = repo.now()

        def ledger(source_kind, source_uid, accounts, event='reversal'):
            c.executemany("""INSERT INTO revenue_ledger_entries(uid,account_code,event_type,source_kind,
                   source_uid,commercial_case_id,debit_cents,credit_cents,currency_code,occurred_at,created_by)
                   VALUES(?,?,?,?,?,?,?,?,'AUD',?,?)""",
                          [(new_uid('ledger'), account, event, source_kind, source_uid, case['id'],
                            debit, credit, now, actor) for account, debit, credit in accounts])

        expected = {
            invoice['uid']: ('invoice', 'invoiced', {
                ('AccountsReceivable', final_base_cents, 0), ('ClientRevenue', 0, final_base_cents),
            }),
            extra['uid']: ('payment', 'received', {
                ('Bank', extra_cents, 0), ('AccountsReceivable', 0, extra_cents),
            }),
        }
        for source_uid, (kind, event, entries) in expected.items():
            rows = c.execute("""SELECT source_kind,event_type,commercial_case_id,currency_code,
                                account_code,debit_cents,credit_cents
                                FROM revenue_ledger_entries WHERE source_uid=?""", (source_uid,)).fetchall()
            if len(rows) != 2 or {tuple(row) for row in rows} != {
                (kind, event, case['id'], 'AUD', *entry) for entry in entries
            }:
                raise ValueError('原发票或收款分录不完整或已冲销')
        credit_uid = new_uid('credit-note')
        number = RevenueService(repo)._next_number('credit_note', 'CN', int(now[:4]))
        credit_id = c.execute("""INSERT INTO revenue_invoices(uid,document_kind,invoice_number,
                commercial_case_id,billing_account_id,issue_date,currency_code,net_cents,gst_cents,
                gross_cents,status,correction_of_invoice_id,issued_by,issued_at,created_at)
                VALUES(?,'credit_note',?,?,?,?,'AUD',?,0,?,'issued',?,?,?,?)""",
                (credit_uid, number, case['id'], fee['billing_account_id'], now[:10],
                 final_base_cents, final_base_cents, invoice['id'], actor, now, now)).lastrowid
        c.execute("""INSERT INTO revenue_invoice_lines(uid,invoice_id,source_kind,source_uid,student_id,
                    description,quantity,net_cents,gst_cents,gross_cents,sort_order)
                    VALUES(?,?,'fee_item',?,?,?,1,?,0,?,1)""",
                  (new_uid('invoice-line'), credit_id, fee['uid'], student_id, reason,
                   final_base_cents, final_base_cents))
        ledger('legacy_invoice_credit', credit_uid,
               (('AccountsReceivable', 0, final_base_cents), ('ClientRevenue', final_base_cents, 0)))
        ledger('legacy_payment_reversal', extra['uid'],
               (('Bank', 0, extra_cents), ('AccountsReceivable', extra_cents, 0)))
        ledger('client_collection_base_correction', allocation['uid'],
               (('ClientFundsAllocated', extra_cents, 0), ('ClientFeeReceivable', 0, extra_cents)),
               event='adjustment')
        c.execute("UPDATE revenue_payments SET status='reversed' WHERE id=?", (extra['id'],))
        return {**request, 'uid': credit_uid, 'credit_note_id': credit_id,
                'original_payment_id': original['id'], 'settled_base_cents': final_base_cents}

    with repo.fee_write_transaction():
        _authorize(repo, actor, student_id, cycle_id)
        return repo.command(idempotency_key=idempotency_key, command_type='legacy_client_collection_corrected',
                            aggregate_type='invoice', actor_user_id=actor, payload=request, operation=operation)
