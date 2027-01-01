"""School commission settlement forms and evidence links."""

from html import escape
from urllib.parse import urlencode
from revenue.school_commission_settlement import ROOT


def _e(value):
    return escape(str(value or ""),quote=True)


def _money(cents):
    return "待核对" if cents is None else f"AUD {cents/100:,.2f}"


def href(kind,uid,**extra):
    return ROOT+"?"+urlencode({"kind":kind,"target":uid,**extra})


def link(kind,uid):
    return f'<p><a href="{_e(href(kind,uid))}">登记到账、分配与核销</a></p>'


def render(service,csrf,nonce,error=""):
    address = _e(href(service.kind,service.target_uid))
    summary = service.summary()
    receipts = service.receipts()

    def security(part):
        return (f'<input type="hidden" name="csrf" value="{_e(csrf)}">'
                f'<input type="hidden" name="idempotency_key" value="{_e(nonce+":"+part)}">')

    def proof_link(uid):
        url = href(service.kind,service.target_uid,evidence=uid)
        return f'<a href="{_e(url)}" target="_blank" rel="noopener">查看银行凭证</a>'

    notice = f'<p role="alert">{_e(error)}</p>' if error else ""
    header = (f'<section class="revenue-panel"><h1>学校佣金收款与核销</h1>{notice}'
              f'<p>{_e(service.name)} · {_e(service.reference())} · {_e(summary["status"])}</p>'
              f'<p>应收 {_money(summary["total"])} · 已分配 {_money(summary["assigned"])}'
              f' · 待分配 {_money(sum(row["unapplied"] for row in receipts))}</p>')
    if summary["total"] is not None:
        header += f'<p>本单未收 {_money(max(0,summary["total"]-summary["assigned"]))}</p>'
        if summary.get("excess"):
            header += f'<p>多收待处理 {_money(summary["excess"])}</p>'
    if service.kind=="vic" and not summary["lines"]:
        header += "<p>收到银行款项后可先登记。核对 RCTI 学生及期次明细后再分配。</p>"
    entries = []
    for row in summary["lines"]:
        entries.append(f'<li>{_e(row["description"])} · 应收 {_money(row["gross_cents"])}'
                       f' · 已分配 {_money(row["received"])} · 未收 {_money(row["balance"])}</li>')
    details = ('<h2>本单明细</h2><ul>'+"".join(entries)+"</ul>") if entries else ""
    if summary["payments"]:
        details += '<h2>本单分配记录</h2><ul>'+''.join(
            f'<li>{_e(row["received_date"])} · {_money(row["invoice_cents"])}'
            + (f' · {_e(row.get("external_reference"))}' if row.get("external_reference") else "")
            + '</li>' for row in summary["payments"]
        )+"</ul>"
    movement = []
    candidates = service.candidate_lines()
    for row in receipts:
        adjustments = "".join(
            f'<li>{_e(item["day"])} · {_money(item["amount"])} · {_e(item["reason"])} · {proof_link(item["document_uid"])}</li>'
            for item in row["returns"]
        )
        by_line = {line["uid"]:line["description"] for line in candidates}
        distribution = "".join(f'<li>{_e(by_line.get(uid,uid))} · {_money(cents)}</li>'
                               for uid,cents in row["allocated"].items() if cents)
        movement.append(f'<li>{_e(row["day"])} · {_e(row["account"])} / {_e(row["reference"])}'
                        f' · 银行实收 {_money(row["amount"])} · 待分配 {_money(row["unapplied"])}'
                        f' · {proof_link(row["document_uid"])}<ul>{distribution}{adjustments}</ul></li>')
    records = '<h2>银行交易</h2>' + ('<ul>'+"".join(movement)+"</ul>" if movement else '<p>暂无新流程到账记录。</p>')
    legacy = service.legacy_bank()
    if legacy:
        records += '<p>请核对旧登记的日期、金额和银行凭证，再把旧款续接到明细。原流水会保留。</p>'
    legacy_options = "".join(
        f'<option value="{_e(row["uid"])}">{_e(row["received_on"])} · {_money(row["cents"])}</option>'
        for row in legacy
    )
    legacy_fields = (f'<label>维州旧到账<select name="legacy_uid"><option value="">请选择</option>'
                     f'{legacy_options}</select></label>') if legacy else ""
    legacy_action = '<option value="adopt">确认维州旧流水</option>' if legacy else ""
    options = "".join(
        f'<option value="{_e(row["uid"])}">{_e(row["day"])} · {_e(row["reference"])} · {_money(row["amount"])}</option>'
        for row in receipts
    )
    controls = '<h2>登记或分配银行交易</h2>'
    controls += f'''<form method="post" action="{address}" enctype="multipart/form-data" class="revenue-action-form">
        {security("movement")}
        <label>操作<select name="operation">
        <option value="receive">登记到账</option><option value="allocate">分配已登记到账</option>
        <option value="refund">登记退款</option><option value="clawback">登记追回</option>{legacy_action}</select></label>
        {legacy_fields}
        <label>原到账（分配、退款或追回时选择）<select name="receipt_uid"><option value="">请选择</option>{options}</select></label>
        <label>银行交易日期<input type="date" name="day"></label>
        <label>银行交易金额（AUD）<input name="amount" inputmode="decimal"></label>
        <label>收款账户标识<input name="account" maxlength="100"></label>
        <label>银行交易流水号<input name="reference" maxlength="100"></label>
        <label>银行凭证<input type="file" name="proof" accept=".pdf,.png,.jpg,.jpeg"></label>
        <label>退款或追回原因<textarea name="reason" maxlength="595"></textarea></label>'''
    if candidates:
        applicable = [line for line in candidates if line["balance"]>0 or line["received"]>0]
        controls += '<fieldset><legend>分配或冲回金额（AUD，可留空后补）</legend>'
        for line in applicable:
            controls += (f'<label>{_e(line["number"])} · {_e(line["description"])}'
                         f' · 未收 {_money(line["balance"])}<input inputmode="decimal" name="line:{_e(line["uid"])}"></label>')
        controls += '</fieldset>'
    controls += ('<label><input type="checkbox" name="reviewed" value="1" required>'
                 '已核对付款方、流水原件及所选明细</label><button type="submit">确认登记</button></form>')
    if summary["matched"] and summary["status"]!="已核销":
        controls += f'''<form method="post" action="{address}" class="revenue-action-form">
            {security("reconcile")}<input type="hidden" name="operation" value="reconcile">
            <input type="hidden" name="revision" value="{_e(summary["revision"])}">
            <label>核销说明<textarea name="reason" maxlength="600" required></textarea></label>
            <label><input type="checkbox" name="reviewed" value="1" required>已核对每条分配及银行凭证</label>
            <button type="submit">确认核销</button></form>'''
    labels = {"short":"少付待核对","excess":"多付待处理","correction":"凭证或账项更正待核对"}
    notes = ''.join(f'<li>{_e(item["recorded_at"])} · {labels[item["outcome"]]} · {_e(item["note"])}</li>'
                    for item in service.differences())
    differences = f'''<h2>差额核对</h2><ul>{notes}</ul>
        <form method="post" action="{address}" class="revenue-action-form">
        {security("difference")}<input type="hidden" name="operation" value="difference">
        <label>原因<select name="outcome"><option value="short">少付</option><option value="excess">多付</option>
        <option value="correction">凭证或账项更正</option></select></label>
        <label>核对说明<textarea name="reason" maxlength="600" required></textarea></label>
        <label><input type="checkbox" name="reviewed" value="1" required>已核对差额及凭证</label>
        <button type="submit">保存核对记录</button></form>'''
    return header+details+records+controls+differences+"</section>"
