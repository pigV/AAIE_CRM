"""Cash movements shared by the customer billing summary and its detail rows."""
from collections import defaultdict

from revenue.client_refunds import refunds_available
from revenue.receipt_display import legacy_receipt_links, original_currency_receipts


def ordinary_cash_records(connection, fee_ids):
    records = defaultdict(list)
    if not fee_ids:
        return records
    marks = ','.join('?' for _ in fee_ids)
    receipts = original_currency_receipts(connection, fee_ids, by_payment=True)
    payment_ids = sorted({payment_id for shares in receipts.values() for payment_id in shares})
    if payment_ids:
        payment_marks = ','.join('?' for _ in payment_ids)
        payments = {row['id']: row for row in connection.execute(
            f'SELECT id,currency_code,received_date FROM revenue_payments WHERE id IN ({payment_marks})',
            payment_ids,
        )}
        components = {
            (row['fee_item_id'], row['payment_id']): (row['base'], row['gst'], False)
            for row in connection.execute(f"""
                SELECT fee_item_id,payment_id,SUM(allocated_base_cents) base,SUM(gst_cents) gst
                  FROM revenue_client_payment_allocations WHERE fee_item_id IN ({marks})
                 GROUP BY fee_item_id,payment_id
            """, fee_ids)
        }
        if legacy_receipt_links(connection):
            for row in connection.execute(f"""
                SELECT f.id AS fee_id,a.payment_id,il.net_cents,il.gross_cents,
                       SUM(a.allocated_cents) AS allocated_cents
                  FROM revenue_fee_items f
                  JOIN revenue_invoice_lines il ON il.source_kind='fee_item'
                       AND il.source_uid=f.uid AND il.student_id=f.student_id
                  JOIN revenue_invoices i ON i.id=il.invoice_id AND i.commercial_case_id=f.commercial_case_id
                       AND i.status='issued' AND i.document_kind='client_invoice'
                  JOIN revenue_payment_allocations a ON a.invoice_line_id=il.id
                 WHERE f.id IN ({marks}) AND a.payment_id IN ({payment_marks})
                   AND NOT EXISTS(SELECT 1 FROM revenue_client_payment_allocations ca
                                   WHERE ca.payment_id=a.payment_id AND ca.fee_item_id=f.id)
                 GROUP BY f.id,a.payment_id,il.id
            """, (*fee_ids, *payment_ids)):
                key = row['fee_id'], row['payment_id']
                base, gst, pending = components.get(key, (0, 0, False))
                if row['net_cents'] == row['gross_cents']:
                    base += row['allocated_cents']
                elif row['allocated_cents'] == row['gross_cents']:
                    base += row['net_cents']
                    gst += row['gross_cents'] - row['net_cents']
                else:
                    pending = True
                components[key] = base, gst, pending
        for fee_id, shares in receipts.items():
            for payment_id, actual in shares.items():
                base, gst, pending = components.get((fee_id, payment_id), (0, 0, True))
                payment = payments[payment_id]
                records[fee_id].append({
                    'currency_code': payment['currency_code'], 'received_date': payment['received_date'],
                    'actual_cents': actual, 'base_cents': base, 'gst_cents': gst,
                    'components_pending': pending, 'refunds': (),
                })
    if refunds_available(connection):
        for row in connection.execute(f"""
            SELECT a.fee_item_id,COALESCE(r.currency_code,p.currency_code) AS currency_code,
                   r.amount_cents,r.refunded_base_cents,r.refunded_gst_cents,
                   substr(r.refunded_at,1,10) AS refunded_on
              FROM revenue_refunds r
              JOIN revenue_client_payment_allocations a ON a.id=r.client_payment_allocation_id
              JOIN revenue_payments p ON p.id=a.payment_id AND p.uid=r.payment_uid
             WHERE r.status='paid' AND p.status='confirmed' AND a.fee_item_id IN ({marks})
        """, fee_ids):
            records[row['fee_item_id']].append({'currency_code': row['currency_code'], 'refunds': (row,)})
    return records


_AMOUNT_KEYS = ('received_actual_cents', 'refunded_actual_cents', 'net_actual_cents',
                'net_base_cents', 'received_gst_cents', 'net_gst_cents', 'embassy_collection_cents')


def _currency_row(currency):
    return dict.fromkeys(_AMOUNT_KEYS, 0) | {'currency_code': currency, 'components_pending': False}


def cash_breakdown(records, start='', end=''):
    """Group confirmed receipts and paid refunds by their respective local dates."""
    totals = {}

    def within(day):
        if not day:
            return not (start or end)
        return (not start or day >= start) and (not end or day <= end)

    for record in records:
        currency = record['currency_code']
        if 'actual_cents' in record and within(record['received_date']):
            row = totals.setdefault(currency, _currency_row(currency))
            row['received_actual_cents'] += record['actual_cents']
            row['net_base_cents'] += record['base_cents']
            row['received_gst_cents'] += record['gst_cents']
            row['net_gst_cents'] += record['gst_cents']
            row['embassy_collection_cents'] += record.get('embassy_cents', 0)
            row['components_pending'] |= record.get('components_pending', False)
        for refund in record['refunds']:
            if within(refund['refunded_on']):
                row = totals.setdefault(currency, _currency_row(currency))
                row['refunded_actual_cents'] += refund['amount_cents']
                row['net_base_cents'] -= refund['refunded_base_cents'] or 0
                row['net_gst_cents'] -= refund['refunded_gst_cents'] or 0
                row['components_pending'] |= refund['refunded_base_cents'] is None or refund['refunded_gst_cents'] is None
    for row in totals.values():
        row['net_actual_cents'] = row['received_actual_cents'] - row['refunded_actual_cents']
    return [totals[currency] for currency in sorted(totals)]


def billing_cash_columns(breakdown):
    columns = {'cash_breakdown': breakdown}
    for column, key in (
        ('actual_receipts', 'received_actual_cents'),
        ('actual_refunds', 'refunded_actual_cents'),
        ('net_actual_receipts', 'net_actual_cents'),
    ):
        columns[column] = [
            {'currency_code': row['currency_code'], 'amount_cents': row[key]}
            for row in breakdown if row[key] or column == 'net_actual_receipts'
        ]
    return columns


def summarize_billing_cash(rows):
    totals = {}
    for detail in rows:
        for currency_row in detail['cash_breakdown']:
            currency = currency_row['currency_code']
            total = totals.setdefault(currency, _currency_row(currency))
            for key in _AMOUNT_KEYS:
                total[key] += currency_row[key]
            total['components_pending'] |= currency_row['components_pending']
    return [totals[currency] for currency in sorted(totals)]
