"""Collect and review Visa-only service fees from the Revenue workspace."""
from html import escape

from revenue.views import _aud_money, _currency_money, _render_client_payment_form


def render(rows, methods, csrf, token, *, can_record):
    cards = []
    for row in rows:
        case_id = row['case_id']
        outstanding = row['outstanding_base_cents']
        status = ('已归档' if row['archived_at'] else '费用待核对' if outstanding is None else
                  '待收款' if row['received_cents'] == 0 else '部分收款' if outstanding else '已收齐')
        amounts = ''
        if outstanding is not None:
            embassy = row.get('embassy_collection_cents', 0)
            embassy_amount = f'<div><dt>使馆代收</dt><dd>{_aud_money(embassy)}</dd></div>' if embassy else ''
            amounts = (f'<dl class="revenue-money-summary"><div><dt>服务费</dt><dd>{_aud_money(row["net_cents"])}</dd></div>'
                       f'{embassy_amount}<div><dt>未收服务费</dt><dd>{_aud_money(outstanding)}</dd></div></dl>')
        controls = ''
        if can_record and not row['archived_at'] and outstanding and row['uid']:
            options = [{**row, 'fee_item_uid': row['uid'], 'selected': True}]
            form = _render_client_payment_form(options, methods, csrf, token, '',
                                               '/revenue/visa-fees/payment', compact=True)
            if form:
                controls = f'<details class="revenue-inline-collection"><summary>添加收款记录</summary>{form}</details>'
        history = []
        for payment in row['payments']:
            amount = _currency_money(payment['currency_code'], payment['amount_cents'])
            proof = (f' <a href="/revenue/documents/{escape(payment["document_uid"], quote=True)}/view">查看付款凭证</a>'
                     if payment['document_uid'] else '')
            original = payment.get('original_transfer_cents')
            detail = ''
            if original:
                unallocated = _aud_money(payment['unallocated_transfer_cents'])
                detail = f' · 历史收款分配，原始转账 {_aud_money(original)}，整笔未分配 {unallocated} · 澳币对私'
            history.append(f'<li>{escape(payment["received_date"])} · {escape(amount)}{detail}{proof}</li>')
        payments = f'<ul>{"".join(history)}</ul>' if history else ''
        cards.append(f'''<article id="visa-fee-{case_id}" class="revenue-panel revenue-billing-card">
            <h2>{escape(row['name'])} · {escape(row['label'])}</h2>
            <p><a href="/visa-management/cases/{case_id}/workspace">Visa Case #{case_id}</a> · {escape(status)}</p>
            {amounts}{controls}{payments}</article>''')
    content = ''.join(cards) or '<p class="revenue-empty">暂无独立签证收费。</p>'
    return f'''<link rel="stylesheet" href="/assets/revenue.css">
    <main class="revenue-workspace"><header class="revenue-panel">
    <a href="/revenue/billing">返回客户收费</a><h1>独立签证收费</h1></header>{content}</main>
    <script src="/assets/revenue-payment.js" defer></script>'''
