"""Forms and audit timeline for approved school commission invoice adjustments."""
from html import escape

from revenue.school_invoice_corrections import MODES, active_issued, adjustment_delivery, href


def _e(value):
    return escape(str(value), quote=True)


def _hidden(name, value):
    return f'<input type="hidden" name="{name}" value="{_e(value)}">'


def _security(csrf, token, operation):
    return _hidden("csrf",csrf)+_hidden("idempotency_key",token)+_hidden("operation",operation)


def _money(cents):
    return f"AUD {cents/100:,.2f}"


def _link(url, text):
    return f'<a href="{_e(url)}">{_e(text)}</a>'


def render(correction, csrf, token, approval=None):
    original = correction.original
    uid = correction.invoice_uid
    current, records, payments, delivered, revision = correction.state()
    amount = sum(line["net"]+line["gst"] for line in current)
    allocated = sum(line["paid"] for line in current)
    heading = f'<h2>学校佣金发票更正 · {_e(original["invoice_number"])}</h2>'
    original_link = _link(href(uid,document=correction.issue["document_uid"]),"下载原发票 PDF")
    original_info = f'<p>{_e(original["legal_name"])} · {original_link} · 原含税 {_money(original["gross_cents"])}</p>'
    history = "".join(
        f'<li>{_e(record["day"])} · {_e(MODES[record["mode"]])} · {_link(href(uid,document=record["document_uid"]),record["number"])}'
        f' · {_money(record["gross_cents"])} · {_e(record["reason"])} · {_e(record["evidence"])}</li>'
        for record in records
    )
    if history:
        history = "<h3>更正历史</h3><ul>" + history + "</ul>"
    summary = (f'<p>调整后含税 {_money(amount)} · 已到账净额 {_money(allocated)} '
               f'· 未收 {_money(max(0,amount-allocated))} · 多收待处理 {_money(max(0,allocated-amount))}</p>')
    cash = ""
    if payments:
        cash = "<h3>原到账与分配</h3><ul>" + "".join(
            f'<li>{_e(line["received_date"])} · {_e(line["external_reference"])} · {_money(line["invoice_cents"])}</li>'
            for line in payments
        ) + "</ul>"
    if approval:
        descriptions = {line["uid"]:line["description"] for line in current}
        proposed = "".join(
            f'<li>{_e(descriptions[line["line"]])} · 未税 {_money(line["net"])} · GST {_money(line["gst"])}</li>'
            for line in approval["lines"]
        )
        preview_link = _link(href(uid,preview=approval["uid"]),"下载更正草稿 PDF")
        confirmation = (
            f'<p>{preview_link}</p><h3>已核对 · {_e(MODES[approval["mode"]])}</h3><ul>{proposed}</ul>'
            f'<p>{_e(approval["reason"])} · {_e(approval["evidence"])}</p>'
            f'<form method="post" action="{_e(href(uid))}">'
            +_security(csrf, token, "post")+_hidden("approval",approval["uid"])
            +'<button type="submit">确认归档并记账</button></form>'
        )
    else:
        options = ["credit","increase"] if amount else ["replace"]
        if amount and not records and not delivered and not payments:
            options.append("void")
        choices = "".join(f'<option value="{mode}">{_e(MODES[mode])}</option>' for mode in options)
        fields = "".join(
            f'<tr><td>{_e(line["description"])}</td><td>{_money(line["net"])}</td><td>{_money(line["gst"])}</td>'
            f'<td><label>调整未税<input name="net_{_e(line["uid"])}" inputmode="decimal"></label></td>'
            f'<td><label>调整 GST<input name="gst_{_e(line["uid"])}" inputmode="decimal"></label></td></tr>'
            for line in current
        )
        internal = '<label><input type="checkbox" name="internal_only" value="1">确认未对外提供、未申报（仅作废）</label>' if "void" in options else ""
        carry = '<label><input type="checkbox" name="keep_paid" value="1">确认原款留在同付款主体、同学生期次的新单据</label>' if payments else ""
        confirmation = (f'<form method="post" action="{_e(href(uid))}">'+_security(csrf,token,"review")
                        +_hidden("revision",revision)+f'<label>操作<select name="mode">{choices}</select></label>'
                        '<p>Credit Note 填本次冲回额。重开填新的整票金额。补差发票只填增加额。作废自动采用原票金额。</p>'
                        '<table><thead><tr><th>原明细</th><th>当前未税</th><th>当前 GST</th><th>本次未税</th><th>本次 GST</th></tr></thead>'
                        f'<tbody>{fields}</tbody></table>'
                        '<label>更正原因<input name="reason" required maxlength="600"></label>'
                        '<label>凭证或校方确认编号<input name="evidence" required maxlength="400"></label>'
                        +internal+carry+'<label><input type="checkbox" name="reviewed" value="1" required>已核对原票、收款和更正凭证</label>'
                        '<button type="submit">保存审核并查看金额</button></form>')
    receipt = ""
    if latest := active_issued(records):
        if delivery := adjustment_delivery(correction.db, records):
            receipt = f'<p>更正发票收件日 {_e(delivery["received_on"])} · 到期日 {_e(delivery["due_date"])}</p>'
        else:
            receipt = (f'<form method="post" action="{_e(href(uid))}">'+_security(csrf,token,"receipt")
                       +_hidden("revision",revision)+_hidden("document",latest["uid"])
                       +'<label>更正发票收件日<input type="date" name="received_on" required></label>'
                       '<label>校方收件凭证编号<input name="evidence" required maxlength="400"></label>'
                       '<label><input type="checkbox" name="reviewed" value="1" required>已核对校方收件凭证</label>'
                       '<button type="submit">登记更正发票收件</button></form>')
    settle = _link("/revenue/school-commission-settlement?kind=invoice&target="+_e(uid),"收款与核销")
    return '<section class="revenue-panel">'+heading+original_info+summary+history+cash+receipt+confirmation+f'<p>{settle}</p></section>'
