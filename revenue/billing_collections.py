"""Additional assigned customer receipts for the shared billing workspace."""

from collections import defaultdict
from urllib.parse import quote

from revenue.billing_cash import billing_cash_columns, cash_breakdown
from revenue.client_refunds import refunds_available
from revenue.historical_receipts import available as historical_available, effective_actual_cents_sql, service_label
from revenue.independent_visa_fees import NOT_VOIDED, available as independent_available, embassy_collections, fee_rows
from revenue.receipt_display import legacy_receipt_links


def _ordinary_payment_ids(connection):
    ids = {row[0] for row in connection.execute("""
        SELECT DISTINCT a.payment_id FROM revenue_client_payment_allocations a
          JOIN revenue_fee_items f ON f.id=a.fee_item_id WHERE f.status<>'cancelled'
    """)}
    legacy = legacy_receipt_links(connection)
    if legacy:
        ids.update(row[0] for row in connection.execute(
            "SELECT DISTINCT payment_id FROM (" + legacy + ") WHERE fee_item_id IS NOT NULL"
        ))
    return ids


def additional_collections(connection, case_predicate, *, case_uid=""):
    """Choose one source per payment, retaining allocated shares of shared transfers."""
    independent = not case_uid and independent_available(connection)
    historical = historical_available(connection)
    if not independent and not historical:
        return []
    ordinary = _ordinary_payment_ids(connection)
    records = []
    if independent:
        shares = connection.execute(f"""
            WITH allocations AS (
                SELECT payment_id,fee_id,allocated_base_cents,gst_cents,0 AS shared
                  FROM revenue_independent_visa_allocations
                UNION ALL
                SELECT payment_id,fee_id,allocated_base_cents,0,1
                  FROM revenue_independent_visa_historical_allocations
            )
            SELECT p.id AS payment_id,p.uid AS payment_uid,p.currency_code,p.received_date,
                   CASE WHEN a.shared=1 THEN a.allocated_base_cents ELSE p.amount_cents END AS actual_cents,
                   a.allocated_base_cents AS base_cents,a.gst_cents,
                   f.id AS fee_id,f.uid AS uid,f.visa_case_id AS case_id
              FROM allocations a
              JOIN revenue_independent_visa_fees f ON f.id=a.fee_id
              JOIN visa_cases v ON v.id=f.visa_case_id AND v.applicant_id=f.applicant_id
              JOIN revenue_payments p ON p.id=a.payment_id
             WHERE p.status='confirmed' AND p.payment_direction='received' AND p.counterparty_kind='client'
               AND a.allocated_base_cents>0
               AND v.student_id IS NULL AND v.application_cycle_id IS NULL AND {NOT_VOIDED}
             ORDER BY p.received_date DESC,p.id DESC,f.id
        """).fetchall()
        shares = [row for row in shares if row['payment_id'] not in ordinary]
        fee_data = {row['case_id']: row for row in fee_rows(connection, ids=sorted({row['case_id'] for row in shares}))}
        embassy = embassy_collections(connection)
        for share in shares:
            fee = fee_data[share['case_id']]
            embassy_cents = embassy.get((share['fee_id'], share['payment_id']), 0)
            records.append({
                **dict(share), 'kind': 'independent', 'customer_name': fee['name'],
                'fee_type': fee['label'], 'standard_base_cents': fee['net_cents'],
                'outstanding_base_cents': max(0, fee['outstanding_base_cents']),
                'base_cents': share['base_cents'] - embassy_cents, 'embassy_cents': embassy_cents,
                'refunds': (), 'href': f"/revenue/visa-fees#visa-fee-{share['case_id']}",
            })

    if historical:
        has_refunds = refunds_available(connection)
        covered = ordinary | {row['payment_id'] for row in records}
        rows = connection.execute(f"""
            SELECT h.*,p.id AS confirmed_payment_id,p.uid AS payment_uid,p.external_reference,p.received_date AS paid_on,
                   c.uid AS case_uid,{effective_actual_cents_sql('h')} AS collected_cents
              FROM revenue_historical_receipts h
              JOIN revenue_commercial_cases c ON c.id=h.commercial_case_id
                   AND c.student_id=h.student_id AND c.application_cycle_id=h.application_cycle_id
              JOIN revenue_payments p ON p.id=h.payment_id AND p.currency_code=h.currency_code
             WHERE h.status='confirmed'
               AND p.status='confirmed' AND p.payment_direction='received' AND p.counterparty_kind='client'
               AND {case_predicate} AND (?='' OR c.uid=?)
             ORDER BY p.received_date DESC,p.id DESC,h.id
        """, (case_uid, case_uid)).fetchall()
        for row in rows:
            if row['confirmed_payment_id'] in covered or not row['collected_cents']:
                continue
            refunds = connection.execute("""
                SELECT amount_cents,refunded_base_cents,refunded_gst_cents,
                       substr(refunded_at,1,10) AS refunded_on FROM revenue_refunds
                 WHERE payment_uid=? AND status='paid' AND currency_code=?
                   AND client_payment_allocation_id IS NULL
            """, (row['payment_uid'], row['currency_code'])).fetchall() if has_refunds else ()
            settled = row['settled_aud_cents'] or 0
            # A paid refund anchored to this same receipt verifies its original
            # currency cash history even when its AUD service split is unknown.
            if not settled and (not refunds or row['external_reference'] != row['uid']):
                continue
            covered.add(row['confirmed_payment_id'])
            records.append({
                'kind': 'historical', 'uid': row['uid'], 'student_id': row['student_id'],
                'payment_id': row['confirmed_payment_id'], 'payment_uid': row['payment_uid'],
                'currency_code': row['currency_code'], 'received_date': row['paid_on'],
                'actual_cents': (min(row['collected_cents'], settled)
                                 if settled and row['currency_code'] == 'AUD' else row['collected_cents']),
                'base_cents': settled, 'components_pending': not settled,
                'standard_base_cents': row['agreed_aud_cents'] if settled else None,
                'outstanding_base_cents': max(0, (row['agreed_aud_cents'] or 0) - settled) if settled else None,
                'gst_cents': 0, 'embassy_cents': 0, 'refunds': refunds,
                'fee_type': '历史收款 · ' + service_label(dict(row)),
                'href': f"/revenue/cases/{quote(row['case_uid'], safe='')}#payment-{quote(row['payment_uid'], safe='')}",
            })
    return records


def outstanding_collection_balances(records):
    """Retain each visible, known AUD balance once per additional fee."""
    return {record['uid']: record['outstanding_base_cents']
            for record in records if record['outstanding_base_cents']}


def billing_collection_rows(records, active_filter, *, student_name, education_label, start, end):
    grouped = defaultdict(list)
    for record in records:
        grouped[record['uid']].append(record)
    rows = []
    for group in grouped.values():
        first = group[0]
        outstanding = first['outstanding_base_cents']
        if active_filter == 'outstanding' and not outstanding:
            continue
        if active_filter == 'settled' and outstanding != 0:
            continue
        breakdown = cash_breakdown(group, start, end)
        if (start or end) and not breakdown:
            continue
        student_id = first.get('student_id')
        embassy = sum(row['embassy_collection_cents'] for row in breakdown)
        refunded = any(record['refunds'] for record in group)
        rows.append({
            'uid': first['uid'], 'student_id': student_id,
            'student_name': student_name(student_id) if student_id else first['customer_name'],
            'student_education_label': education_label(student_id) if student_id else '',
            'fee_type': first['fee_type'], 'href': first['href'],
            'standard_base_cents': first['standard_base_cents'],
            **billing_cash_columns(breakdown),
            'collected_service_base_cents': sum(row['net_base_cents'] for row in breakdown),
            'gst_collected_cents': sum(row['received_gst_cents'] for row in breakdown),
            'base_received_cents': sum(record['base_cents'] for record in group),
            'embassy_collection_cents': embassy,
            'outstanding_base_cents': outstanding,
            'status': '历史已退款' if refunded else '部分收款' if outstanding else '已收清',
        })
    return rows
