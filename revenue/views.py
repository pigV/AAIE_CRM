"""Presentation-only Revenue views and read-model loader."""

from __future__ import annotations

from html import escape
from urllib.parse import quote, urlencode
import sqlite3

from revenue.read_models import RevenueReadModels, exception_code_label, melbourne_datetime_display
from revenue.urls import cases_url, revenue_home_url
from ui import ASSET_VERSION


def _money(cents: int) -> str:
    value = int(cents)
    sign = "-" if value < 0 else ""
    value = abs(value)
    return f"{sign}${value // 100:,}.{value % 100:02d}"


def _currency_money(currency_code: str, cents: int) -> str:
    value = int(cents)
    sign = "-" if value < 0 else ""
    value = abs(value)
    code = str(currency_code).upper()
    symbol = {"AUD": "$", "CNY": "¥"}.get(code, "")
    return f"{sign}{code} {symbol}{value // 100:,}.{value % 100:02d}"


def _aud_money(cents: int) -> str:
    return f"AUD {_money(cents)}"


_PAYMENT_STATUS_TONES = {
    "已收清": "success",
    "部分收款": "progress",
    "待收款": "pending",
}


def _payment_status_badge(label: str) -> str:
    tone = _PAYMENT_STATUS_TONES.get(label, "neutral")
    return f'<span class="revenue-status-pill revenue-status-pill--{tone}">{escape(label)}</span>'


def _first_year_tuition_summary(components):
    sections = []
    for component in components:
        rows = []
        for record in component["records"]:
            source = escape(record["source_label"] or (
                "已关联学费凭证" if record["evidence_document_id"] else "待关联凭证"
            ))
            if record["document_uid"]:
                href = "/revenue/documents/" + quote(record["document_uid"], safe="") + "/view"
                source += f' · <a href="{href}" target="_blank" rel="noopener">查看学费凭证</a>'
            intake = (f'{record["intake_year"]} · {escape(record["intake_grade"] or "")} · '
                      if record["intake_year"] else "")
            amount = _currency_money(record["currency_code"], record["tuition_cents"])
            rows.append(f'<p>{intake}已保存首年学费 {amount} · {source}</p>')
        if rows:
            sections.append(f'<div><h3>{escape(component["school_name"])} · 首年学费</h3>{"".join(rows)}</div>')
    return "".join(sections)


def render_student_revenue_context(data: dict) -> str:
    stream_labels = {
        "school_education": "中小学",
        "higher_education": "高等教育",
    }
    rows = data.get("rows") or []
    if not rows:
        return (
            '<section class="student-revenue-context">'
            '<div class="empty">该学生暂未建立收费与佣金档案。</div></section>'
        )
    items = "".join(
        '<li class="student-revenue-context__item">'
        f'<a href="{escape(str(row["href"]), quote=True)}">'
        f'<strong>申请周期 #{int(row["application_cycle_id"])}</strong>'
        f'<span>{escape(stream_labels.get(str(row["education_stream"]), str(row["education_stream"])))}</span>'
        f'<span>周期状态：{escape(str(row["cycle_status"]))}</span>'
        f'<span>档案状态：{escape(str(row["case_status"]))}</span>'
        f'<small>更新：{escape(str(row["updated_at_display"]))}</small>'
        '</a></li>'
        for row in rows
    )
    return (
        '<section class="student-revenue-context">'
        '<header><h3>收费与佣金档案</h3>'
        '<p>按权威申请周期查看客户收费、学校佣金、发票、收款和对账。</p></header>'
        f'<ul>{items}</ul></section>'
    )


def _workspace_tabs(tabs: list[dict]) -> str:
    return "".join(
        f'<a class="revenue-tab{" is-active" if tab.get("active") else ""}" '
        f'href="{escape(str(tab["href"]), quote=True)}"'
        f'{" aria-current=\"page\"" if tab.get("active") else ""}>'
        f'{escape(str(tab["label"]))}</a>'
        for tab in tabs
    )


def _hidden_security(csrf: str, token: str, suffix: str) -> str:
    key = f"revenue-ui:{token}:{suffix}"
    return (
        f'<input type="hidden" name="csrf" value="{escape(str(csrf), quote=True)}">'
        f'<input type="hidden" name="idempotency_key" value="{escape(key, quote=True)}">'
    )


def _combined_collection_form(source: dict, options: list, action: str, csrf: str, token: str) -> str:
    payment_uid = str(source["payment_uid"])
    choices = "".join(
        f'<option value="{escape(item["fee_item_uid"], quote=True)}">'
        f'{escape(item["description"])} · 未收 {_aud_money(item["outstanding_base_cents"])}</option>'
        for item in options
    )
    first_balance = options[0]["outstanding_base_cents"]
    default_amount = f"{first_balance // 100}.{first_balance % 100:02d}" if len(options) == 1 else ""
    return f"""<details class="revenue-inline-payment">
      <summary>分配同笔到账的余额</summary>
      <form class="revenue-action-form" method="post" action="{escape(action, quote=True)}">
        {_hidden_security(csrf, token, "combined-" + payment_uid)}
        <input type="hidden" name="source_payment_uid" value="{escape(payment_uid, quote=True)}">
        <label>分配到<select name="fee_item_uid" required>{choices}</select></label>
        <label>同笔到账总额（CNY）<input name="combined_original_total" inputmode="decimal" required></label>
        <label>本次分配金额（AUD）<input name="combined_allocated_aud" inputmode="decimal" value="{default_amount}" required></label>
        <label>原交易单号（选填）<input name="combined_reference" maxlength="160"></label>
        <label class="revenue-action-form__wide"><span><input type="checkbox" value="1" name="combined_confirmed" required>
          我已核对付款凭证和到账总额，确认两项收费来自同一笔转账。</span></label>
        <p class="revenue-action-form__wide">沿用已存凭证，只登记尚未分配的原币金额。</p>
        <button type="submit" class="primary">保存同笔到账分配</button>
      </form>
    </details>"""


def _render_client_payment_form(
    payment_options: list[dict], payment_methods: list[dict],
    csrf: str, token: str, operator_badge: str,
    action_url: str = "/revenue/billing/payment",
    *, compact: bool = False,
) -> str:
    fee_options = "".join(
        f'<option value="{escape(str(item["fee_item_uid"]), quote=True)}"'
        f' data-outstanding-base-cents="{int(item["outstanding_base_cents"])}"'
        f'{" selected" if item.get("selected") else ""}>'
        f'{escape(str(item["label"]))} · 未收 {_money(int(item["outstanding_base_cents"]))}</option>'
        for item in payment_options
    )
    method_options = "".join(
        f'<option value="{escape(str(item["code"]), quote=True)}" '
        f'data-currency="{escape(str(item["currency_code"]), quote=True)}" '
        f'data-gst-basis-points="{int(item["gst_rate_basis_points"])}">'
        f'{escape(str(item["label"]))}</option>'
        for item in payment_methods
    )
    if not fee_options or not method_options:
        return ""
    suffix = 'client-payment-' + str(payment_options[0]['fee_item_uid']) if compact else 'client-payment'
    heading = '' if compact else f'<div><span class="revenue-eyebrow">{operator_badge}</span><h2>添加客户收款</h2><p>请记录本次实际收款金额并上传付款凭证，最终金额由服务器校验。</p></div>'
    reference = '<label>交易参考（选填）<input name="external_reference" maxlength="120"></label>'
    if compact:
        reference = f'<details class="revenue-action-form__wide"><summary>补充交易参考（选填）</summary>{reference}</details>'
    return f"""<section class="{'revenue-inline-payment' if compact else 'revenue-action-panel'}">{heading}
      <form method="post" action="{escape(action_url, quote=True)}" enctype="multipart/form-data"
            class="revenue-action-form revenue-payment-form" data-revenue-payment-form{' data-inline-payment' if compact else ''}>
        {_hidden_security(csrf, token, suffix)}
        <label{' hidden' if compact else ''}>收费项目<select name="fee_item_uid" required data-fee-item>{'' if compact else '<option value="">请选择</option>'}{fee_options}</select></label>
        <label>付款方式<select name="payment_method_code" required data-payment-method><option value="">请选择</option>{method_options}</select></label>
        <p class="revenue-payment-method-help revenue-action-form__wide">支付宝 / 微信 / 国内私人账户：实际收到人民币。现金 / 澳洲账户：实际收到澳元。澳洲公司账号 GST 10%。</p>
        <label>实际到账币种<input name="actual_currency_code" value="" readonly required data-actual-currency></label>
        <label data-actual-field><span data-actual-amount-label>实际到账金额</span>
          <span class="revenue-money-input"><span data-actual-prefix>—</span><input type="text" inputmode="decimal" autocomplete="off" data-actual-major required></span>
          <input type="hidden" name="actual_amount_cents" data-actual-cents>
        </label>
        <label>本次收款分配金额
          <span class="revenue-money-input"><span>AUD $</span><input type="text" inputmode="decimal" autocomplete="off" data-base-major required></span>
          <input type="hidden" name="allocated_base_cents" data-base-cents>
          <small data-outstanding-base>当前未收服务费：AUD $0.00</small>
          <small>默认填写未收余额，可按本次实收调整。</small>
        </label>
        <label>收款日期<input type="date" name="received_date" required></label>
        {reference}
        <section class="revenue-payment-preview revenue-action-form__wide" aria-live="polite" data-payment-preview>
          <div><span>本次分配金额</span><strong data-preview-base>AUD $0.00</strong></div>
          <div><span data-preview-gst-label>GST</span><strong data-preview-gst>AUD $0.00</strong></div>
          <div><span>应收总额</span><strong data-preview-gross>AUD $0.00</strong></div>
        </section>
        <label class="revenue-action-form__wide">付款凭证 *（PNG、JPG/JPEG 或 PDF）
          <input type="file" name="payment_evidence" accept=".png,.jpg,.jpeg,.pic,.pdf,image/png,image/jpeg,application/pdf" required>
        </label>
        <p class="notice error revenue-action-form__wide" role="alert" aria-live="assertive" data-payment-error hidden></p>
        <button type="submit" class="primary">保存收款</button>
      </form></section>"""


def _client_refund_controls(item, action, csrf, token, *, can_record, historical=False):
    history = []
    for refund in item.get("refunds") or []:
        document_uid = escape(str(refund["evidence_document_uid"]), quote=True)
        refund_date = refund["refunded_at"] if historical else melbourne_datetime_display(refund["refunded_at"])
        history.append(
            f'<li><strong>{_currency_money(refund["currency_code"], refund["amount_cents"])}</strong>'
            f' <span>{escape(refund_date)}</span>'
            f'<p>{escape(refund["reason"])}</p>'
            f'<p>登记人 {escape(refund["operator"] or str(refund["recorded_by"]))} · '
            f'{escape(melbourne_datetime_display(refund["created_at"]))} · '
            f'<a href="/revenue/documents/{document_uid}/download">下载退款凭证</a></p></li>'
        )
    refund_history = (
        '<details class="revenue-refund-history" open><summary>退款记录</summary>'
        f'<ul>{"".join(history)}</ul></details>' if history else ""
    )
    if item.get("refund_requires_review"):
        return refund_history + '<p>历史实退明细待核对</p>'
    remaining = int(item.get("refund_remaining_cents") or 0)
    if not can_record or remaining <= 0:
        return refund_history
    payment_uid = escape(str(item["payment_uid"]), quote=True)
    currency = escape(str(item["currency_code"]))
    maximum = f"{remaining // 100}.{remaining % 100:02d}"
    received_date = escape(str(item['received_date']), quote=True)
    date_field = f'<label>实际退款日期<input name="refunded_at" type="date" min="{received_date}" required></label>'
    if not historical:
        date_field = f'''<label>实际退款时间（墨尔本）<input name="refunded_at" type="datetime-local" min="{received_date}T00:00" required></label>
        <label>夏令时偏移（仅在重复时段选择）<select name="melbourne_offset"><option value="">自动</option><option value="+11:00">AEDT · UTC+11</option><option value="+10:00">AEST · UTC+10</option></select></label>'''
    return refund_history + f"""
    <details class="revenue-refund-action">
      <summary>登记退款</summary>
      <form method="post" action="{escape(action, quote=True)}" enctype="multipart/form-data" class="revenue-action-form" data-client-refund-form>
        {_hidden_security(csrf, token, 'client-refund-' + str(item['payment_uid']))}
        <input type="hidden" name="payment_uid" value="{payment_uid}">
        <p class="revenue-action-form__wide">仅登记已完成的退款。可退余额 {_currency_money(item['currency_code'], remaining)}</p>
        <label>退款金额（{currency}）<input name="amount" type="number" min="0.01" max="{maximum}" step="0.01" required></label>
        {date_field}
        <label class="revenue-action-form__wide">退款原因<textarea name="reason" maxlength="1000" required></textarea></label>
        <label class="revenue-action-form__wide">退款凭证（PNG、JPG 或 PDF）<input name="refund_evidence" type="file" accept=".png,.jpg,.jpeg,.pic,.pdf" required></label>
        <button type="submit" class="primary">确认登记退款</button>
      </form>
    </details>"""


def _client_cash_summary(summary, action, active_filter):
    if not summary:
        return ""
    show_embassy = any(row.get("embassy_collection_cents") for row in summary["rows"])
    embassy_header = '<th scope="col">使馆代收（AUD）</th>' if show_embassy else ''
    rows = "".join(
        f'<tr><th scope="row">{escape(row["currency_code"])}</th>'
        f'<td>{_currency_money(row["currency_code"], row["received_actual_cents"])}</td>'
        f'<td>{_currency_money(row["currency_code"], row["refunded_actual_cents"])}</td>'
        f'<td>{_currency_money(row["currency_code"], row["net_actual_cents"])}</td>'
        f'<td>{_aud_money(row["net_base_cents"])}</td>'
        f'<td>{_aud_money(row["net_gst_cents"])}</td>'
        + (f'<td>{_aud_money(row.get("embassy_collection_cents", 0))}</td>' if show_embassy else '')
        + '</tr>'
        for row in summary["rows"]
    )
    if not rows:
        message = summary["error"] or "该时段暂无符合当前筛选的收款或退款。"
        rows = f'<tr><td colspan="6" class="revenue-empty">{escape(message)}</td></tr>'
    partial_components = (
        '<p>部分历史收退款的 AUD 分摊待核对，净基础费和净 GST 仅汇总已核对金额。</p>'
        if any(row["components_pending"] for row in summary["rows"]) else ""
    )
    return f"""
    <section class="revenue-panel" aria-labelledby="client-cash-summary">
      <div class="revenue-panel-heading"><h2 id="client-cash-summary">客户净收款</h2></div>
      <form method="get" action="{escape(action, quote=True)}" class="revenue-search-form revenue-cash-filters" aria-label="按墨尔本日期筛选净收款">
        <input type="hidden" name="filter" value="{escape(active_filter, quote=True)}">
        <label>开始日期<input name="cash_start" type="date" value="{escape(summary['start'], quote=True)}"></label>
        <label>结束日期<input name="cash_end" type="date" value="{escape(summary['end'], quote=True)}"></label>
        <button type="submit" class="secondary">查询净收款</button>
      </form>
      <p>汇总与下方明细使用同一筛选。收款按到账日期，退款按实际退款日期。</p>
      {partial_components}
      <div class="revenue-table-scroll"><table class="revenue-table">
        <thead><tr><th scope="col">原收款币种</th><th scope="col">到账</th><th scope="col">实退</th><th scope="col">净到账</th><th scope="col">净基础费（AUD）</th><th scope="col">净 GST（AUD）</th>{embassy_header}</tr></thead>
        <tbody>{rows}</tbody>
      </table></div>
    </section>"""


def _render_workspace_action(data: dict, csrf: str, token: str) -> str:
    action = data.get("action")
    can_administer = bool(data.get("can_administer", True))
    operator_badge = "管理员操作" if can_administer else "授权操作"
    confirm_badge = "管理员确认" if can_administer else "授权确认"
    unavailable = escape(str(data.get("action_unavailable_message") or ""))
    if not action:
        return f'<aside id="revenue-action" class="revenue-action-note"><strong>当前无可执行操作</strong><p>{unavailable}</p></aside>'
    kind = action.get("kind")
    if kind == "billing_operations":
        payment_html = _render_client_payment_form(
            action.get("payment_options") or [],
            action.get("payment_methods") or [],
            csrf, token, operator_badge,
            str(action.get("payment_action") or "/revenue/billing/payment"),
        )
        receipt_forms = "".join(
            f"""<form method="post" action="{escape(str(action.get('receipt_action') or '/revenue/billing/receipt'), quote=True)}" class="revenue-action-form">
              {_hidden_security(csrf, token, 'client-receipt-' + str(item['payment_uid']))}
              <input type="hidden" name="payment_uid" value="{escape(str(item['payment_uid']), quote=True)}">
              <div class="revenue-action-form__wide"><strong>{escape(str(item['student_id']))} · {escape(str(item['description']))}</strong>
              <p>{escape(str(item['received_date']))} · {_currency_money(str(item['currency_code']), int(item['amount_cents']))}</p></div>
              <button type="submit" class="primary">生成收据</button>
            </form>"""
            for item in action.get("receipt_options") or []
        )
        receipt_html = (
            f'<section class="revenue-action-panel"><div><span class="revenue-eyebrow">{operator_badge}</span><h2>生成客户收据</h2><p>一笔收款只签发一份不可静默覆盖的收据。</p></div>{receipt_forms}</section>'
            if receipt_forms else ""
        )
        method_labels = {
            "cash": "现金", "alipay": "支付宝", "wechat": "微信",
            "cn_personal_account": "国内私人账户",
            "au_personal_account": "澳洲私人账号", "au_company_account": "澳洲公司账号",
        }
        history_rows = "".join(
            f'<tr id="payment-{escape(str(item["payment_uid"]), quote=True)}">'
            f'<td>{escape(str(item["student_id"]))}</td>'
            f'<td>{escape(str(item["description"]))}</td>'
            f'<td>{escape(method_labels.get(str(item["method_code_snapshot"]), str(item["method_code_snapshot"])))}</td>'
            f'<td>{_currency_money(str(item["currency_code"]), int(item["amount_cents"]))}</td>'
            f'<td>{_money(int(item["allocated_base_cents"]))}</td>'
            f'<td>{_money(int(item["gst_cents"]))}</td>'
            f'<td>{escape(str(item["received_date"]))}</td>'
            f'<td>{("<a href=\"/revenue/documents/" + escape(str(item["evidence_document_uid"]), quote=True) + "/view\">查看凭证</a>") if item.get("evidence_document_uid") else "—"}</td>'
            f'<td>{("<a href=\"/revenue/documents/" + escape(str(item["receipt_document_uid"]), quote=True) + "/view\">" + escape(str(item["receipt_number"])) + "</a>") if item.get("receipt_document_uid") else "待生成"}</td>'
            f'<td>{_client_refund_controls(item, action.get("refund_action") or "/revenue/billing/refund", csrf, token, can_record=bool(data.get("can_record_client_refund", can_administer))) or "—"}</td>'
            "</tr>"
            for item in action.get("payment_history") or []
        )
        history_html = (
            '<section class="revenue-panel"><div class="revenue-panel-heading"><div><span class="revenue-eyebrow">不可变历史</span><h2>客户收款与收据</h2></div></div>'
            '<div class="revenue-table-wrap"><table class="revenue-table"><thead><tr><th>学生</th><th>收费项目</th><th>付款方式</th><th>实际到账</th><th>AUD 基础费</th><th>GST</th><th>收款日期</th><th>付款凭证</th><th>收据</th><th>退款</th></tr></thead>'
            f'<tbody>{history_rows}</tbody></table></div></section>'
            if history_rows else ""
        )
        return f'<div id="revenue-action">{payment_html}{receipt_html}{history_html}</div>'
    if kind == "direct_operations":
        claim_html = ""
        if action.get("claims"):
            claim_html = _render_workspace_action(
                {**data, "action": {"kind": "direct_claim", "options": action["claims"]}},
                csrf, token,
            )
        invoice_options = "".join(
            f'<option value="{escape(str(item["uid"]), quote=True)}">{escape(str(item["claim_number"]))} · {_money(int(item["gross_cents"]))}</option>'
            for item in action.get("unbilled_claims") or []
        )
        invoice_html = f"""<section class="revenue-action-panel"><div><span class="revenue-eyebrow">{operator_badge}</span><h2>签发直接佣金发票</h2><p>仅显示已签发且尚未建立发票的 Claim。</p></div>
        <form method="post" action="/revenue/direct-commission/invoice" class="revenue-action-form">
          {_hidden_security(csrf, token, 'direct-invoice')}
          <label>佣金申领<select name="claim_uid" required>{invoice_options}</select></label>
          <label>签发日期<input type="date" name="issue_date" required></label>
          <label>到期日期<input type="date" name="due_date"></label>
          <button type="submit" class="primary">签发佣金发票</button>
        </form></section>""" if invoice_options else ""
        payment_options = "".join(
            f'<option value="{escape(str(item["commission_line_uid"]), quote=True)}|{escape(str(item["institution_entity_uid"]), quote=True)}">{escape(str(item["label"]))} · 待收 {_money(int(item["outstanding_cents"]))}</option>'
            for item in action.get("payments") or []
        )
        payment_html = f"""<section class="revenue-action-panel"><div><span class="revenue-eyebrow">{confirm_badge}</span><h2>记录机构佣金收款</h2><p>收款不得超过已签发 Claim 的未收余额。</p></div>
        <form method="post" action="/revenue/direct-commission/payment" class="revenue-action-form">
          {_hidden_security(csrf, token, 'direct-payment')}
          <label>佣金项目<select name="payment_target" required>{payment_options}</select></label>
          <label>收款金额（整数分）<input type="number" name="amount_cents" min="1" step="1" required></label>
          <label>收款日期<input type="date" name="received_date" required></label>
          <button type="submit" class="primary">确认收款与对账</button>
        </form></section>""" if payment_options else ""
        return f'<div id="revenue-action">{claim_html}{invoice_html}{payment_html}</div>'
    if kind == "master_agent_operations":
        import_html = ""
        if action.get("pairs"):
            import_html = _render_workspace_action(
                {**data, "action": {"kind": "statement_import", "pairs": action["pairs"]}},
                csrf, token,
            )
        confirm_forms = "".join(
            f"""<form method="post" action="/revenue/master-agent/match/confirm" class="revenue-action-form">
              {_hidden_security(csrf, token, 'ma-confirm-' + str(item['uid']))}
              <input type="hidden" name="suggestion_uid" value="{escape(str(item['uid']), quote=True)}">
              <div><strong>建议匹配 {_money(int(item['suggested_amount_cents']))}</strong></div>
              <button type="submit" class="primary">确认匹配</button>
            </form>"""
            for item in action.get("suggestions") or []
        )
        confirm_html = f'<section class="revenue-action-panel"><div><span class="revenue-eyebrow">{confirm_badge}</span><h2>确认匹配建议</h2><p>建议本身不产生财务权威，必须逐笔确认。</p></div><div>{confirm_forms}</div></section>' if confirm_forms else ""
        invoice_options = "".join(
            f'<option value="{escape(str(item["uid"]), quote=True)}">{escape(str(item.get("student_reference") or "未指定学生"))} · {_money(int(item["payable_cents"]))}</option>'
            for item in action.get("invoice_items") or []
        )
        invoice_html = f"""<section class="revenue-action-panel"><div><span class="revenue-eyebrow">{operator_badge}</span><h2>签发一级代理发票</h2><p>仅显示已确认匹配的对账单项目。</p></div>
        <form method="post" action="/revenue/master-agent/invoice" class="revenue-action-form">
          {_hidden_security(csrf, token, 'ma-invoice')}
          <label>对账项目<select name="statement_item_uid" required>{invoice_options}</select></label>
          <label>签发日期<input type="date" name="issue_date" required></label>
          <label>到期日期<input type="date" name="due_date"></label>
          <button type="submit" class="primary">签发一级代理发票</button>
        </form></section>""" if invoice_options else ""
        payment_options = "".join(
            f'<option value="{escape(str(item["item_uid"]), quote=True)}|{escape(str(item["master_uid"]), quote=True)}">{escape(str(item.get("student_reference") or "未指定学生"))} · 待收 {_money(int(item["outstanding_cents"]))}</option>'
            for item in action.get("payments") or []
        )
        payment_html = f"""<section class="revenue-action-panel"><div><span class="revenue-eyebrow">{confirm_badge}</span><h2>记录一级代理收款</h2><p>收款分配至已确认的 Statement Item。</p></div>
        <form method="post" action="/revenue/master-agent/payment" class="revenue-action-form">
          {_hidden_security(csrf, token, 'ma-payment')}
          <label>对账项目<select name="payment_target" required>{payment_options}</select></label>
          <label>收款金额（整数分）<input type="number" name="amount_cents" min="1" step="1" required></label>
          <label>收款日期<input type="date" name="received_date" required></label>
          <button type="submit" class="primary">确认收款与对账</button>
        </form></section>""" if payment_options else ""
        return f'<div id="revenue-action">{import_html}{confirm_html}{invoice_html}{payment_html}</div>'
    if kind in {"contract_upload", "contract_management"}:
        entities = "".join(
            f'<option value="{escape(str(item["uid"]), quote=True)}">{escape(str(item["label"]))}</option>'
            for item in action.get("entities") or []
        )
        upload_form = f"""<section class="revenue-action-panel"><div><span class="revenue-eyebrow">{operator_badge}</span><h2>登记佣金合同</h2><p>上传后建立不可原位覆盖的草稿版本；智能提取仅产生建议，失败时安全转人工审核。</p></div>
        <form method="post" action="/revenue/contracts/upload" enctype="multipart/form-data" class="revenue-action-form">
          {_hidden_security(csrf, token, 'contract-upload')}
          <label>合作方<select name="entity_uid" required>{entities}</select></label>
          <label>合同类型<select name="contract_kind" required><option value="direct_commission">直接佣金</option><option value="master_agent">一级代理</option><option value="other">其他</option></select></label>
          <label>生效日期<input type="date" name="effective_from" required></label>
          <label>参考编号<input name="reference_code" maxlength="100"></label>
          <label class="revenue-action-form__wide">合同文件<input type="file" name="contract_file" accept=".pdf,.docx" required></label>
          <button type="submit" class="primary">登记合同版本</button>
        </form></section>""" if entities else ""
        contract_options = "".join(
            f'<option value="{escape(str(item["uid"]), quote=True)}">{escape(str(item["label"]))}</option>'
            for item in action.get("manual_contracts") or []
        )
        manual_form = f"""<section class="revenue-action-panel"><div><span class="revenue-eyebrow">人工后备</span><h2>登记人工提取建议</h2><p>用于智能提取不可用的情况；登记后仍须由管理员单独审核确认。</p></div>
        <form method="post" action="/revenue/contracts/manual-extraction" class="revenue-action-form">
          {_hidden_security(csrf, token, 'contract-manual-extraction')}
          <label>合同版本<select name="contract_version_uid" required>{contract_options}</select></label>
          <label>字段<select name="field_name" required><option value="commission_rate_basis_points">佣金比例（基点）</option><option value="gst_basis_points">消费税比例（基点）</option><option value="fixed_commission_cents">固定佣金（分）</option><option value="minimum_commission_cents">最低佣金（分）</option><option value="maximum_commission_cents">最高佣金（分）</option><option value="tuition_cents">学费（分）</option></select></label>
          <label>建议值<input name="suggested_value" inputmode="numeric" required></label>
          <label>条款参考<input name="clause_reference" maxlength="100"></label>
          <label class="revenue-action-form__wide">证据说明<textarea name="evidence_text" required></textarea></label>
          <button type="submit" class="primary">登记待审核建议</button>
        </form></section>""" if contract_options else ""
        field_labels = {
            "commission_rate_basis_points": "佣金比例（基点）",
            "gst_basis_points": "消费税比例（基点）",
            "fixed_commission_cents": "固定佣金（分）",
            "minimum_commission_cents": "最低佣金（分）",
            "maximum_commission_cents": "最高佣金（分）",
            "tuition_cents": "学费（分）",
        }
        review_forms = "".join(
            f"""<form method="post" action="/revenue/contracts/extraction/review" class="revenue-action-form revenue-review-form">
              {_hidden_security(csrf, token, 'contract-review-' + str(item['uid']))}
              <input type="hidden" name="extraction_uid" value="{escape(str(item['uid']), quote=True)}">
              <div class="revenue-action-form__wide"><strong>{escape(str(item['entity_name']))} · {escape(field_labels.get(str(item['field_name']), '合同字段'))}</strong><p>{escape(str(item.get('evidence_text') or '未提供证据说明'))}</p></div>
              <label>确认值<input name="confirmed_value" value="{escape(str(item.get('suggested_value') or ''), quote=True)}" required></label>
              <label>审核决定<select name="decision" required><option value="accept">确认</option><option value="reject">拒绝</option></select></label>
              <button type="submit" class="primary">提交审核</button>
            </form>"""
            for item in (action.get("pending_extractions") or []) if can_administer
        )
        review_section = (
            f'<section class="revenue-action-panel"><div><span class="revenue-eyebrow">管理员确认</span><h2>审核提取建议</h2><p>建议本身不会激活合同或产生财务影响。</p></div>{review_forms}</section>'
            if can_administer and review_forms else ""
        )
        activatable_options = "".join(
            f'<option value="{escape(str(item["uid"]), quote=True)}">{escape(str(item["label"]))}</option>'
            for item in action.get("activatable_contracts") or []
        )
        activation_form = f"""<section class="revenue-action-panel"><div><span class="revenue-eyebrow">最终确认</span><h2>激活合同版本</h2><p>仅显示所有金额与比例字段均已由管理员确认的合同。</p></div>
        <form method="post" action="/revenue/contracts/activate" class="revenue-action-form">
          {_hidden_security(csrf, token, 'contract-activate')}
          <label>合同版本<select name="contract_version_uid" required>{activatable_options}</select></label>
          <button type="submit" class="primary">确认激活</button>
        </form></section>""" if can_administer and activatable_options else ""
        return f'<div id="revenue-action">{upload_form}{manual_form}{review_section}{activation_form}</div>'
    if kind == "statement_import":
        pairs = "".join(
            f'<option value="{escape(str(item["master_agent_entity_uid"]), quote=True)}|{escape(str(item["provider_entity_uid"]), quote=True)}">{escape(str(item["label"]))}</option>'
            for item in action.get("pairs") or []
        )
        return f"""<section id="revenue-action" class="revenue-action-panel"><div><span class="revenue-eyebrow">{operator_badge}</span><h2>导入对账单</h2><p>CSV 金额必须使用整数分；分成由已激活规则统一计算，匹配建议仍需确认。</p></div>
        <form method="post" action="/revenue/master-agent/import" enctype="multipart/form-data" class="revenue-action-form">
          {_hidden_security(csrf, token, 'statement-import')}
          <label>一级代理与院校<select name="entity_pair" required>{pairs}</select></label>
          <label>对账单编号<input name="statement_reference" required maxlength="100"></label>
          <label>开始日期<input type="date" name="period_start"></label>
          <label>结束日期<input type="date" name="period_end"></label>
          <label class="revenue-action-form__wide">CSV 文件<input type="file" name="statement_file" accept=".csv,text/csv" required></label>
          <button type="submit" class="primary">导入对账单</button>
        </form></section>"""
    if kind == "direct_claim":
        options = "".join(
            f'<option value="{escape(str(item["commission_line_uid"]), quote=True)}|{int(item["instalment_no"])}">{escape(str(item["label"]))} · {_money(int(item["claimable_cents"]))}</option>'
            for item in action.get("options") or []
        )
        return f"""<section id="revenue-action" class="revenue-action-panel"><div><span class="revenue-eyebrow">{operator_badge}</span><h2>签发直接佣金申领</h2><p>仅显示已确认可申领的期次；签发后使用调整或追回进行更正。</p></div>
        <form method="post" action="/revenue/direct-commission/claim" class="revenue-action-form">
          {_hidden_security(csrf, token, 'direct-claim')}
          <label>可申领项目<select name="claim_target" required>{options}</select></label>
          <label>申领金额（整数分）<input type="number" name="claimed_cents" min="1" step="1" required></label>
          <label>申领日期<input type="date" name="claim_date" required></label>
          <button type="submit" class="primary">签发申领</button>
        </form></section>"""
    if kind == "client_payment":
        return (
            '<aside id="revenue-action" class="revenue-action-note">'
            '<strong>请刷新客户收费工作区</strong>'
            '<p>旧版收款表单已停用，系统不会显示或提交缺少付款方式权威的收款操作。</p></aside>'
        )
    return f'<aside id="revenue-action" class="revenue-action-note"><strong>当前无可执行操作</strong><p>{unavailable}</p></aside>'


def render_contract_analysis(draft, csrf, token, *, school_id=None, onboarding=False, compact=False):
    from revenue.school_contract_extract import FIELD_LABELS, TUITION_PERIODS

    prefix = "configurable" if school_id else "toorak"
    school_field = f'<input type="hidden" name="school_id" value="{int(school_id)}">' if school_id else ""
    if onboarding:
        school_field += '<input type="hidden" name="onboarding" value="1">'
    uid = escape(draft["uid"], quote=True)
    doc = quote(draft["document_uid"], safe="")
    analysis = draft.get("analysis")
    analyze = f"""<form method="post" action="/revenue/contracts/school/{prefix}-analyze">
      {_hidden_security(csrf, token, prefix + "-analyze")}
      {school_field}<input type="hidden" name="draft_uid" value="{uid}">
      <button type="submit">{"重新分析 PDF" if analysis else "分析 PDF"}</button>
    </form>"""
    if not analysis:
        return f'<h4>合同条款确认</h4><p>分析后可逐项对照原文。</p>{analyze}'
    review = draft.get("review")
    stale = bool(review and review["run"] != analysis["run"])
    saved = (f'草稿已保存 · {escape(review["recorded_at"])}' if review else '各项尚待确认')
    if stale:
        saved += '。PDF 已重新分析，请按新结果重新确认。'
    status = {"read": "", "partial": "部分 PDF 页面未能读取。", "unreadable": "PDF 暂无法读取，可以重试或手填。"}
    if compact:
        analyze = ""
    rows, details = [], []
    essentials = {"school_name", "invoice_email", "tuition_period", "rate", "local_rate", "international_rate",
                  "start", "end", "conditions", "gst"}
    for name, label in FIELD_LABELS.items():
        finding = analysis["fields"].get(name)
        if not finding:
            continue
        previous = review["fields"].get(name, {}) if review and not stale else {}
        decision = previous.get("decision", "pending")
        value = previous["value"] if onboarding and previous else (previous.get("value") or finding["value"])
        sources = "".join(
            f'<li><a href="/revenue/documents/{doc}/view#page={int(proof["page"])}" target="_blank" rel="noopener">'
            f'PDF 第 {int(proof["page"])} 页 · {escape(proof["clause"])}</a>'
            f'<blockquote lang="en">{escape(proof["text"])}</blockquote></li>'
            for proof in finding["sources"]
        )
        suggested = ("发现冲突，待确认" if finding.get("conflict") else
                     (escape(finding["value"]) or "待确认"))
        if finding["derived"]:
            suggested += "（按生效日和合同年限计算）"
        options = "".join(
            f'<option value="{key}"{" selected" if decision == key else ""}'
            f'{" disabled" if key == "accept" and not finding["value"] else ""}>{caption}</option>'
            for key, caption in (("pending", "待确认"), ("accept", "确认建议值"), ("edit", "使用修订值"))
        )
        if name == "tuition_period":
            periods = "".join(
                f'<option value="{key}"{" selected" if value == key else ""}>{caption}</option>'
                for key, caption in TUITION_PERIODS.items()
            )
            editor = f'<select name="value_{name}"><option value="">待确认</option>{periods}</select>'
        elif name == "invoice_email":
            editor = f'<input type="email" name="value_{name}" maxlength="254" value="{escape(value, quote=True)}">'
        elif name == "school_name":
            editor = f'<input name="value_{name}" maxlength="200" value="{escape(value, quote=True)}" required>'
        elif name == "gst":
            tax = "".join(f'<option value="{key}"{" selected" if value == key else ""}>{caption}</option>'
                          for key, caption in (("", "待确认"), ("none", "不适用"),
                                               ("exclusive", "另加 10%"), ("inclusive", "已含 10%")))
            editor = f'<select name="value_{name}">{tax}</select>'
        else:
            editor = f'<textarea name="value_{name}" rows="2" maxlength="3000">{escape(value)}</textarea>'
        proof_html = f"<ul>{sources}</ul>" if sources else "<p>暂无可核对的英文原文。</p>"
        if onboarding:
            hint = ("合同未明确收票邮箱，请向学校核对后填写。"
                    if name == "invoice_email" and not finding["value"] else "")
            if name == "school_name" and not sources:
                hint = "预填学校资料库名称，请按合同核对。"
            control = (f'<label>{label}{editor}</label><input type="hidden" name="decision_{name}" value="input">'
                       f'{f"<small>{hint}</small>" if hint else ""}'
                       f'{f"<details><summary>查看合同出处</summary>{proof_html}</details>" if sources else ""}')
            (rows if name in essentials else details).append(f'<div>{control}</div>')
            continue
        rows.append(f"""<fieldset><legend>{label}</legend>
          <p>建议值 · {suggested}</p>{proof_html}
          <label>确认方式<select name="decision_{name}">{options}</select></label>
          <label>修订值 {editor}</label></fieldset>""")
    extra = (f'<details class="revenue-action-form__wide"><summary>其他条款和原文</summary>'
             f'<div class="revenue-action-form">{"".join(details)}</div></details>') if details else ""
    return f"""<h4>合同条款确认</h4><p>{saved} {status[analysis["status"]]}</p>{analyze}
      <form method="post" action="/revenue/contracts/school/{prefix}-review" class="revenue-action-form">
        {_hidden_security(csrf, token, prefix + "-review")}
        {school_field}<input type="hidden" name="draft_uid" value="{uid}">
        <input type="hidden" name="analysis_run" value="{escape(analysis["run"], quote=True)}">
        {"".join(rows)}{extra}
        <button class="primary" type="submit">{"确认并保存条款" if onboarding else "保存确认结果到草稿"}</button>
      </form>"""


def _toorak_contract_configuration(data, csrf, token):
    schools = data.get("toorak_schools") or []
    if not schools:
        return ""
    options = "".join(f'<option value="{int(s["id"])}">{escape(s["school_name"])}</option>'
                      for s in schools)
    links = "".join(
        f'<li><a href="/revenue/contracts?contract={quote(d["uid"], safe="")}">'
        f'{escape(d["school_name"])} · V1 待登记 · {escape(d["uid"][-8:])}</a></li>'
        for d in data["toorak_drafts"]
    )
    detail = ""
    draft = data["toorak_draft"]
    if draft:
        categories = (("subclass_188", "Subclass 188"), ("other_resident_confirmed", "已确认的其他居民签证"),
                      ("full_student", "完整学生签证"), ("unknown", "无法确认"))
        def select_visa(name, selected):
            items = "".join(f'<option value="{key}"{" selected" if key == selected else ""}>{label}</option>'
                            for key, label in categories)
            return f'<select name="{name}">{items}</select>'

        analysis_panel = render_contract_analysis(draft, csrf, token) if data.get("allow_contract_analysis") else ""
        review = draft.get("review") or {}
        fields = review.get("fields", {}) if review.get("run") == (draft.get("analysis") or {}).get("run") else {}
        start, end, gst = (escape(fields.get(name, {}).get("value", ""), quote=True)
                           for name in ("start", "end", "gst"))
        gst_options = "".join(f'<option value="{key}"{" selected" if key == gst else ""}>{label}</option>'
                              for key, label in (("", "待确认"), ("none", "不适用"),
                                                 ("exclusive", "另加 10%"), ("inclusive", "已含 10%")))
        preview_terms = (f'<p>预览采用草稿已确认的生效日 {start or "待确认"}、到期日 {end or "待确认"} 和 GST。</p>'
                         if analysis_panel and (draft.get("analysis") or draft.get("review")) else
                         f'<label>GST<select name="gst_mode">{gst_options}</select></label>'
                         f'<label>协议生效日<input type="date" name="effective_from" value="{start}"></label>'
                         f'<label>确认到期日<input type="date" name="effective_to" value="{end}"></label>')
        terms = "" if analysis_panel else """<p>本地首年学费 5% · 第 7 页 §7(a)(i)｜国际首年学费 17% · 第 7 页 §7(a)(ii)</p>
        <p>申领须有代理招募及署名申请、注册、向学校支付课程费、开学和有效发票。直接申请无佣金。学校收到有效发票后 30 天内付款。</p>"""
        detail = f"""<p><a href="/revenue/documents/{quote(draft["document_uid"], safe="")}/download">下载 PDF 原件</a></p>
        {terms}{analysis_panel}
        <form method="post" action="/revenue/contracts/school/toorak-preview" class="revenue-action-form">
          {_hidden_security(csrf, token, "toorak-preview")}
          <input type="hidden" name="draft_uid" value="{escape(draft["uid"], quote=True)}">
          <label>本地档签证 {select_visa("local_visa", "subclass_188")}</label>
          <label>首年本地学费样本（AUD）<input name="local_tuition" inputmode="decimal" required></label>
          <label>国际档签证 {select_visa("international_visa", "full_student")}</label>
          <label>首年国际学费样本（AUD）<input name="international_tuition" inputmode="decimal" required></label>
          {preview_terms}
          <button class="primary" type="submit">分别预览两档</button>
        </form>"""
    signed = ('<label><input type="checkbox" name="signed_confirmed" value="1" required>'
              '已核对这是双方签署的合同原件</label>') if data.get("formal") else ""
    return f"""<section class="revenue-panel"><h3>Toorak College · 双档规则</h3>
      <form method="post" action="/revenue/contracts/school/toorak-draft" enctype="multipart/form-data" class="revenue-action-form">
        {_hidden_security(csrf, token, "toorak-draft")}
        <label>学校<select name="school_id">{options}</select></label>
        <label>合同原件<input type="file" name="contract_file" accept=".pdf,application/pdf" required></label>
        {signed}<button class="primary" type="submit">登记待确认草稿</button>
      </form><ul>{links}</ul>{detail}</section>"""


def render_toorak_commission_preview(preview, csrf, token):
    def amount(cents):
        return "待确认" if cents is None else _money(cents)

    labels = {"local": "首年本地学费", "international": "首年国际学费"}
    rows = []
    for row in preview["rows"]:
        outcome = "Needs Attention：签证与学费档不匹配或尚未确认。"
        if row["commission_cents"] is not None:
            outcome = (f'样本 {_money(row["tuition_cents"])} · 佣金 {_money(row["commission_cents"])}'
                       f' · GST {amount(row["gst_cents"])} · 合计 {amount(row["total_cents"])}')
        rows.append(f'<li>{labels[row["tuition_kind"]]} · {row["rate_basis_points"] / 100:g}%'
                    f' · {escape(row["source"])}<br>{outcome}</li>')
    fields = {**preview["confirmation_fields"], "preview_digest": preview["digest"]}
    gst_labels = {None: "待确认", "none": "不适用", "exclusive": "另加 10%", "inclusive": "已含 10%"}
    gst = gst_labels[preview["gst_mode"]]
    start = escape(preview["effective_from"] or "待确认")
    end = escape(preview["effective_to"] or "待确认")
    action = '<p>两档匹配结果、GST 或协议有效期待确认，暂不能激活。</p>'
    if preview.get("analysis_preview"):
        action = "<p>本页用于核对佣金金额，合同仍为待确认草稿。</p>"
    if preview["can_activate"]:
        hidden = "".join(f'<input type="hidden" name="{key}" value="{escape(value, quote=True)}">'
                         for key, value in fields.items())
        action_label = "确认并激活两档规则" if preview.get("formal") else "确认并在测试库整套激活"
        action = f"""<form method="post" action="/revenue/contracts/school/toorak-activate">
          {_hidden_security(csrf, token, "toorak-activate")}{hidden}
          <button class="primary" type="submit">{action_label}</button>
        </form>"""
    return f"""<section class="revenue-panel"><h2>{escape(preview["school_name"])} · 双档佣金预览</h2>
      <a href="/revenue/documents/{quote(preview["document_uid"], safe="")}/download">下载 PDF 原件</a>
      <p>GST {gst} · 生效日 {start} · 到期日 {end}</p>
      <ul>{''.join(rows)}</ul>{action}
      <a href="/revenue/contracts?contract={quote(fields["draft_uid"], safe="")}">返回合同草稿</a>
    </section>"""


def _school_contract_configuration(data: dict, csrf: str, token: str) -> str:
    schools = "".join(
        f'<option value="{int(school["id"])}">{escape(school["school_name"])}</option>'
        for school in data["schools"]
    )
    bindings = data["bindings"]
    upload_options = "".join(
        f'<option value="{int(binding["id"])}">{escape(binding["school_name"])} · '
        f'{escape(binding["legal_name"])}</option>'
        for binding in bindings if not binding["contract_uid"]
    )
    registered = "".join(
        f'<li><a href="/revenue/contracts?contract={escape(quote(binding["contract_uid"], safe=""), quote=True)}">'
        f'{escape(binding["school_name"])} · {escape(binding["legal_name"])}</a></li>'
        for binding in bindings if binding["contract_uid"]
    )
    bind_form = f"""
      <form method="post" action="/revenue/contracts/school/bind" class="revenue-action-form">
        {_hidden_security(csrf, token, "school-bind")}
        <label>学校<select name="school_id" required>{schools}</select></label>
        <label>签约及付款主体<input name="legal_name" maxlength="200" required></label>
        <label>绑定生效日<input type="date" name="effective_from" required></label>
        <button class="primary" type="submit">绑定学校佣金主体</button>
      </form>""" if schools else ""
    upload_form = f"""
      <form method="post" action="/revenue/contracts/school/upload" enctype="multipart/form-data" class="revenue-action-form">
        {_hidden_security(csrf, token, "school-upload")}
        <label>已绑定学校<select name="school_id" required>{upload_options}</select></label>
        <label>合同参考编号<input name="reference_code" maxlength="100"></label>
        <label>合同生效日<input type="date" name="effective_from" required></label>
        <label>合同到期日<input type="date" name="effective_to" required></label>
        <label>已签 PDF<input name="contract_file" type="file" accept=".pdf,application/pdf" required></label>
        <button class="primary" type="submit">登记学校合同 V1</button>
      </form>""" if upload_options else ""
    detail = ""
    contract = data.get("contract")
    if contract:
        school = contract["school"]
        uid = escape(contract["uid"], quote=True)
        document_uid = escape(quote(contract["document_uid"], safe=""), quote=True)
        detail = f"""<section class="revenue-panel">
          <h3>{escape(school["school_name"])} · 合同 V{int(contract["version_no"])}</h3>
          <p>付款主体 {escape(school["legal_name"])} · 参考编号 {escape(contract["reference_code"] or "—")}</p>
          <p>有效期 {escape(contract["effective_from"])} 至 {escape(contract["effective_to"] or "—")}</p>
          <a href="/revenue/documents/{document_uid}/download">下载 PDF 原件</a>"""
        if contract.get("toorak_package"):
            detail += '<p>双档已在测试库激活 · 首年本地学费 5% / 首年国际学费 17%</p>'
        elif contract["rule_uid"]:
            rate = int(contract["rate_basis_points"])
            required = "需要 COE 和对应文件" if contract["required_document"] else "无附加材料要求"
            detail += (
                f'<p>规则已在测试库激活 · 佣金比例 {rate // 100}.{rate % 100:02d}% '
                f'· 开学后 {int(contract["commencement_days"])} 天 · {required}</p>'
                f'<p>来源 {escape(contract["clause_reference"] or "—")} · '
                f'{escape(contract["evidence_text"] or "—")}</p>'
            )
        if contract["status"] == "draft":
            detail += f"""
          <form method="post" action="/revenue/contracts/school/preview" class="revenue-action-form">
            {_hidden_security(csrf, token, "school-preview")}
            <input type="hidden" name="school_id" value="{int(school["id"])}">
            <input type="hidden" name="contract_version_uid" value="{uid}">
            <label>计佣学费样本（AUD）<input name="sample_tuition" inputmode="decimal" required></label>
            <label>单期佣金比例（%）<input name="rate_percent" inputmode="decimal" required></label>
            <label>GST<select name="gst_mode"><option value="exclusive">佣金另加 10% GST</option></select></label>
            <label>开学后可申领天数<input name="commencement_days" type="number" min="0" max="365" required></label>
            <label><input name="required_coe" type="checkbox" value="1"> 需要 COE 及对应文件</label>
            <label>来源页码或条款<input name="clause_reference" maxlength="100" required></label>
            <label class="revenue-action-form__wide">条款证据<textarea name="evidence_text" maxlength="2000" required></textarea></label>
            <button class="primary" type="submit">预览佣金规则</button>
          </form>"""
        detail += "</section>"
    links = ""
    if data.get("allow_invoicing",True):
        links = ('<p><a href="/revenue/school-commission-invoices">按学校开具佣金发票</a>'
                 ' · <a href="/revenue/commission-invoice-templates">编辑佣金发票模板</a></p>')
    elif data.get("allow_invoice_preview"):
        links = '<p><a href="/revenue/school-commission-invoices">预览学校佣金发票</a></p>'
    if data.get("formal"):
        bind_form = upload_form = ""
    mode = "隔离测试环境 · " if data.get("simulation",True) else ""
    return f"""<section class="revenue-panel" aria-label="学校佣金合同配置">
      <h2>学校佣金合同配置</h2><p>{mode}人工核对已签合同</p>
      {links}
      {_toorak_contract_configuration(data, csrf, token)}
      {bind_form}{upload_form}<ul>{registered}</ul>{detail}
    </section>"""


def render_school_commission_preview(preview: dict, csrf: str, token: str) -> str:
    fields = {**preview["confirmation_fields"], "preview_digest": preview["digest"]}
    hidden_fields = "".join(
        f'<input type="hidden" name="{escape(key, quote=True)}" value="{escape(str(value), quote=True)}">'
        for key, value in fields.items()
    )
    contract_uid = quote(str(fields["contract_version_uid"]), safe="")
    contract = preview["contract"]
    document_uid = quote(contract["document_uid"], safe="")
    clause = escape(str(fields["clause_reference"]))
    evidence = escape(str(fields["evidence_text"]))
    required = "需要 COE 和对应文件" if fields["required_coe"] == "1" else "无附加材料要求"
    rate = escape(str(fields["rate_percent"]))
    days = escape(str(fields["commencement_days"]))
    return f"""<section class="revenue-panel">
      <h2>学校佣金规则预览</h2>
      <p>{escape(contract["school_name"])} · {escape(contract["legal_name"])} · 合同 V1</p>
      <p>参考编号 {escape(contract["reference_code"] or "—")} · 有效期
        {escape(contract["effective_from"])} 至 {escape(contract["effective_to"])}</p>
      <a href="/revenue/documents/{escape(document_uid, quote=True)}/download">下载 PDF 原件</a>
      <p>样本学费 {_money(preview["tuition_cents"])} · 单期比例 {rate}%</p>
      <p>净佣金 {_money(preview["net_cents"])} · GST {_money(preview["gst_cents"])} · 合计 {_money(preview["gross_cents"])}</p>
      <p>开学后 {days} 天 · {required}</p><p>来源 {clause} · {evidence}</p>
      <form method="post" action="/revenue/contracts/school/activate">
        {_hidden_security(csrf, token, "school-activate")}{hidden_fields}
        <button class="primary" type="submit">确认条款并在测试库激活</button>
      </form>
      <a href="/revenue/contracts?contract={escape(contract_uid, quote=True)}">返回合同</a>
    </section>"""


_STUDENT_CASE_STATUS_TONES = {
    **_PAYMENT_STATUS_TONES,
    "进行中": "progress",
    "已暂停": "pending",
    "可申领": "pending",
    "已收款": "success",
    "已申领": "progress",
    "已确认": "success",
    "预测中": "progress",
    "在办 · 待补建财务档案": "pending",
}


def _student_case_status_badge(label: str) -> str:
    if label == "—":
        return label
    tone = _STUDENT_CASE_STATUS_TONES.get(label, "neutral")
    return f'<span class="revenue-status-pill revenue-status-pill--{tone}">{escape(label)}</span>'


def _student_link(row):
    sid = quote(str(row.get("student_id") or ""), safe="")
    name = escape(str(row.get("student_name") or "姓名待关联"))
    if not sid:
        return name
    return f'<a class="revenue-row-link" href="/students/{sid}">{name}</a>' + _student_education_badge(row)


def _collection_lines(row):
    visa = row.get("visa_fee")
    if visa:
        if visa["net_cents"] is None:
            return "费用待核对"
        amount = _aud_money(visa["net_cents"])
        remaining = visa["outstanding_base_cents"]
        status = "已收齐" if not remaining else "待收 " + _aud_money(remaining)
        return escape(f"应收 {amount} · {status}")
    from revenue.client_payments import CLIENT_PAYMENT_METHODS
    from revenue.historical_receipt_views import money
    lines = []
    for _, currency, method, amount in row.get("collection_lines") or []:
        label = CLIENT_PAYMENT_METHODS.get(method, ("", method or "方式未填写"))[1]
        lines.append(escape(label + " " + money(amount, currency or "币种未填写")))
    return "<br>".join(lines) or "未收款"


def _student_case_cards(rows, columns, empty_message: str, *, hidden: bool) -> str:
    labels = {column["key"]: column["label"] for column in columns}
    cards = []
    for row in rows:
        name = escape(str(row.get("student_name") or "—")) + _student_education_badge(row)
        student_id = escape(str(row.get("student_id") or "—"))
        status = _student_case_status_badge(str(row.get("status") or "—"))
        financial = (
            f'<div><dt>收费金额</dt><dd>{_collection_lines(row)}</dd></div>'
            f'<div><dt>佣金状态</dt><dd>{_student_case_status_badge(str(row.get("commission_status") or "—"))}</dd></div>'
        )
        details = "".join(
            f'<div><dt>{escape(labels.get(key, {"billing_status":"收费状态", "commission_status":"佣金状态"}.get(key, key)))}</dt><dd>{escape(str(row.get(key) or "—"))}</dd></div>'
            for key in ("classification", "business_type", "institution", "intake", "updated_at_display")
        )
        body = (
            '<div class="revenue-student-card__heading">'
            f'<div><strong>{name}</strong><span>{student_id}</span></div>{status}</div>'
            f'<dl class="revenue-student-card__financial">{financial}</dl>'
            f'<dl class="revenue-student-card__details">{details}</dl>'
        )
        href = row.get("href")
        if href:
            card = f'<a class="revenue-student-card" href="{escape(str(href), quote=True)}">{body}</a>'
        else:
            card = f'<div class="revenue-student-card">{body}</div>'
        cards.append(f"<li>{card}</li>")
    content = "".join(cards) or f'<li class="revenue-empty">{escape(empty_message)}</li>'
    visibility = " hidden" if hidden else ""
    return f'<ul class="revenue-student-cards" role="list" aria-label="学生档案"{visibility}>{content}</ul>'


def _student_education_badge(row):
    label = row.get('student_education_label')
    if not label:
        return ''
    return (' <span class="status student-education-name-badge" data-student-education-kind>'
            + escape(str(label)) + '</span>')


def render_revenue_workspace_page(
    data: dict, csrf: str, action_token: str = "", mobile: bool = False
) -> str:
    """Render one of the six read-only Revenue workspaces."""

    columns = data.get("columns") or []
    case_list = data.get("name") == "cases"
    result_rows = data.get("rows") or []
    empty_message = str(data.get("empty_message") or "暂无记录。")
    billing = data.get("name") == "billing"

    def money_class(column):
        return ' class="revenue-amount-cell"' if billing and column.get("kind") == "money" else ""

    header = "".join(
        f'<th scope="col"{money_class(column)}>{escape(str(column["label"]))}</th>'
        for column in columns
    )
    rows = []
    for row in result_rows if not (case_list and mobile) else ():
        cells = []
        for index, column in enumerate(columns):
            key = str(column["key"])
            raw = row.get(key)
            if key in {"actual_receipts", "actual_refunds", "net_actual_receipts"}:
                value = " / ".join(
                    _currency_money(item["currency_code"], int(item["amount_cents"])) for item in (raw or [])
                ) or ("—" if key == "actual_refunds" else "未收款")
            elif column.get("kind") == "money":
                value = ("待核对" if billing and row.get("allocation_pending") else "—") if raw is None else _money(int(raw))
            else:
                value = "—" if raw in (None, "") else str(raw)
            content = escape(value)
            if key == 'student_name':
                content += _student_education_badge(row)
            elif billing and key == "fee_type" and row.get("embassy_collection_cents"):
                content += (
                    f'<br><small>服务费 {_aud_money(row["collected_service_base_cents"])}'
                    f' · 使馆代收 {_aud_money(row["embassy_collection_cents"])}</small>'
                )
            if index == 0 and row.get("href"):
                content = (
                    f'<a class="revenue-row-link" href="{escape(str(row["href"]), quote=True)}">'
                    f'{content}</a>'
                )
            if case_list and key == "collection_lines":
                content = _collection_lines(row)
            elif billing and key == "status" and value in _PAYMENT_STATUS_TONES:
                content = _payment_status_badge(value)
            elif case_list and key in {"billing_status", "commission_status", "status"}:
                content = _student_case_status_badge(value)
            cells.append(f"<td{money_class(column)}>{content}</td>")
        selected = " is-selected" if row.get("selected") else ""
        rows.append(f'<tr class="revenue-data-row{selected}">{"".join(cells)}</tr>')
    if not rows:
        rows.append(
            f'<tr><td colspan="{max(1, len(columns))}" class="revenue-empty">'
            f'{escape(empty_message)}</td></tr>'
        )
    filters = "".join(
        f'<a class="revenue-filter{" is-active" if item.get("active") else ""}" '
        f'href="{escape(str(item["href"]), quote=True)}"'
        f'{" aria-current=\"page\"" if item.get("active") else ""}>'
        f'{escape(str(item["label"]))}</a>'
        for item in data.get("filters") or []
    )
    coverage_items = []
    for item in data.get("coverage_cards") or []:
        content = (
            f'<span>{escape(str(item["label"]))}</span>'
            f'<strong>{int(item["count"])}</strong>'
        )
        href = item.get("href")
        if href:
            coverage_items.append(
                f'<a class="revenue-coverage-card" href="{escape(str(href), quote=True)}">{content}</a>'
            )
        else:
            coverage_items.append(f'<div class="revenue-coverage-card">{content}</div>')
    coverage = (
        '<section class="revenue-panel revenue-coverage-panel">'
        '<div class="revenue-panel-heading"><div><span class="revenue-eyebrow">权威数据</span>'
        '<h2>业务覆盖</h2></div></div>'
        f'<div class="revenue-coverage-grid">{"".join(coverage_items)}</div></section>'
        if coverage_items else ""
    )
    controls = data.get("search_controls") or {}
    contract_search = ""
    if controls and data.get("name") == "contracts":
        type_options = (
            ("", "全部机构类型"), ("school", "学校"),
            ("higher_education_provider", "高等教育机构"),
            ("master_agent", "一级代理"), ("other", "其他"),
        )
        options = "".join(
            f'<option value="{escape(value, quote=True)}"'
            f'{" selected" if controls.get("institution_type") == value else ""}>'
            f'{escape(label)}</option>'
            for value, label in type_options
        )
        contract_search = f"""<form method="get" action="/revenue/contracts" class="revenue-search-form" aria-label="合同筛选">
          <input type="hidden" name="filter" value="{escape(str(data.get('active_filter') or 'all'), quote=True)}">
          <label>搜索<input name="q" value="{escape(str(controls.get('q') or ''), quote=True)}" placeholder="合作方或合同类型"></label>
          <label>机构类型<select name="institution_type">{options}</select></label>
          <label>州<input name="state" value="{escape(str(controls.get('state') or ''), quote=True)}" placeholder="例如 VIC"></label>
          <label>城市<input name="city" value="{escape(str(controls.get('city') or ''), quote=True)}" placeholder="例如 Melbourne"></label>
          <button type="submit" class="secondary">筛选</button>
        </form>"""
    if case_list:
        contract_search = f"""<form method="get" action="{escape(str(data.get('cases_href') or '/revenue/cases'), quote=True)}" class="revenue-search-form" aria-label="学生搜索">
          <input type="hidden" name="filter" value="{escape(str(data.get('active_filter') or 'all'), quote=True)}">
          <label>学生编号、姓名或 Visa Case<input name="q" value="{escape(str(controls.get('q') or ''), quote=True)}" placeholder="Student Number / Student Name"></label>
          <button type="submit" class="secondary">搜索</button></form>"""
    pagination = data.get("pagination") or {}
    paging = ""
    if pagination:
        links = " ".join(f'<a href="{escape(str(pagination[key]), quote=True)}">{label}</a>'
                         for key, label in (("previous", "上一页"), ("next", "下一页")) if pagination.get(key))
        page_summary = f'共 {int(pagination["total"])} 位学生 · 第 {int(pagination["page"])} / {int(pagination["pages"])} 页'
        if pagination.get("visa_count"):
            page_summary = f'共 {int(pagination["total"])} 份档案（含 {pagination["visa_count"]} 宗独立签证） · 第 {pagination["page"]} / {pagination["pages"]} 页'
        page_links = f'<div class="revenue-pagination__links">{links}</div>' if links else ""
        paging = f'<nav class="revenue-pagination" aria-label="学生分页"><span>{page_summary}</span>{page_links}</nav>'
    student_detail = ""
    collection_assets = ""
    detail = data.get("student_detail")
    if detail:
        if detail["state"] == "not_found":
            content = "未找到符合条件的学生。"
        else:
            content = f'<h2>{_student_link(detail)} · {escape(str(detail["student_id"]))}</h2>'
            cases = detail.get("cases") or []
            if cases:
                content += "<ul>" + "".join(
                f'<li><a href="{escape(str(case["href"]), quote=True)}">{escape(str(case["business_type"]))} · {escape(str(case["intake"]))} · {escape(str(case["status"]))}</a>'
                f' · 收费：{escape(str(case["billing_status"]))} · 佣金：{escape(str(case["commission_status"]))}</li>' for case in cases) + "</ul>"
            else:
                missing = detail.get("missing_case") or {}
                content += (f'<p>{escape(str(missing.get("status") or "未建立财务档案"))}</p>'
                            f'<p>{escape(str(missing.get("explanation") or "请先核对申请周期与合同归属。"))}</p>')
            entry = detail.get("collection_entry") or {}
            can_record = data.get("can_record_historical_receipts", data.get("can_administer", False))
            if not cases and not mobile and can_record and entry.get("available") and entry.get("cycles"):
                from revenue.historical_receipt_views import _editor
                editor = _editor(entry, csrf, action_token, new_label="添加收款记录", compact=True)
                content += editor
                if editor:
                    collection_assets = '<link rel="stylesheet" href="/assets/historical-receipts.css?v=20261127b"><script src="/assets/historical-receipts.js?v=20261230" defer></script>'
            historical = detail.get("historical_receipts") or []
            if historical:
                from revenue.historical_receipt_views import money as historical_money
                from revenue.historical_receipts import service_label, list_summary
                content += '<div class="revenue-history-group"><h3>历史收款与凭证</h3>'
                for receipt in historical:
                    status = list_summary(receipt)
                    amount = historical_money(receipt.get("actual_cents"), receipt.get("currency_code") or "币种待核实")
                    agreed = receipt.get("agreed_aud_cents")
                    agreed_text = f' · 议定金额：{historical_money(agreed, "AUD")}' if agreed is not None else ''
                    proofs = ''.join(
                        f'<a href="{escape(str(proof["view_url"]), quote=True)}" target="_blank" rel="noopener">查看{"历史服务费收据" if proof.get("evidence_kind") == "external_receipt" else "付款凭证"}</a> '
                        for proof in receipt.get("evidence") or [] if proof.get("view_url")
                    ) or '付款凭证待补'
                    content += (
                        '<article class="revenue-payment-entry">'
                        f'<h4>{escape(service_label(receipt))} · 周期 #{escape(str(receipt.get("application_cycle_id") or "待核实"))}</h4>'
                        f'<p>{escape(status)} · 原币金额：{escape(amount)}{escape(agreed_text)}</p>'
                        f'<p>收款日期：{escape(str(receipt.get("received_date") or "待核实"))} · {proofs}</p></article>'
                    )
                content += '</div>'
        student_detail = f'<section class="revenue-panel" aria-label="学生收入与佣金详情">{content}</section>'
    action_content = (
        '<aside id="revenue-action" class="revenue-action-note">'
        '<strong>移动端仅提供查看与筛选</strong>'
        '<p>合同上传、对账单导入、正式申领与收款确认请在桌面端完成。</p></aside>'
        if mobile else _render_workspace_action(data, csrf, action_token)
    )
    if billing and not data.get("student_context"):
        action_content = ""
    if billing:
        from urllib.parse import urlencode
        selected_sid = (data.get("student_detail") or {}).get("student_id") or (data.get("search_controls") or {}).get("q", "")
        historical_href = ("/mobile/revenue/historical-receipts" if mobile else "/revenue/historical-receipts") + ("?" + urlencode({"student":selected_sid}) if selected_sid else "")
        action_content = '<section class="revenue-panel"><a href="' + escape(historical_href, quote=True) + '">历史收款与凭证核对</a></section>' + action_content
        if data.get("independent_visa_fees_available"):
            action_content = '<section class="revenue-panel"><a href="/revenue/visa-fees">独立签证收费</a></section>' + action_content
    multi = data.get("multischool_commission")
    if (not mobile and data.get("can_administer") and data.get("school_commission")
            and not multi):
        action_content = _school_contract_configuration(
            data["school_commission"], csrf, action_token
        ) + action_content
    school_list = ""
    if not mobile and multi:
        from revenue.multischool_views import render_multischool_configuration
        school_list = render_multischool_configuration(multi, csrf, action_token)
        if not multi["can_register"]:
            action_content = school_list + action_content
            school_list = ""
    mobile_variant = " revenue-workspace-page--mobile" if mobile else ""
    access_badge = "仅限管理员" if data.get("can_administer", True) else "已授权用户"
    revenue_home_href = str(data.get("revenue_home_href") or "/revenue")
    student_context = data.get("student_context") or {}
    if student_context:
        case_href = str(student_context["case_href"])
        breadcrumb = (
            f'<nav class="revenue-breadcrumb" aria-label="面包屑"><a href="{escape(revenue_home_href, quote=True)}">收入与佣金</a>'
            f'<span aria-hidden="true">/</span><a href="{escape(case_href, quote=True)}">收费与佣金档案</a>'
            f'<span aria-hidden="true">/</span><strong>当前学生客户收费</strong></nav>'
        )
        back_href = case_href
        back_label = "返回该学生档案"
    else:
        breadcrumb = (
            f'<nav class="revenue-breadcrumb" aria-label="面包屑"><a href="{escape(revenue_home_href, quote=True)}">收入与佣金</a>'
            f'<span aria-hidden="true">/</span><strong>{escape(str(data["title"]))}</strong></nav>'
        )
        back_href = revenue_home_href
        back_label = "返回总览"
    table = (
        '<div class="revenue-table-scroll"><table>'
        f'<thead><tr>{header}</tr></thead><tbody>{"".join(rows)}</tbody></table></div>'
    )
    if case_list:
        cards = _student_case_cards(result_rows, columns, empty_message, hidden=not mobile)
        results = cards if mobile else table + cards
        toolbar = (
            '<div class="revenue-student-list-toolbar">'
            f'{contract_search}<nav class="revenue-filters" aria-label="筛选">{filters}</nav></div>'
        )
        refresh_fields = "".join(
            f'<input type="hidden" name="{key}" value="{escape(str(value), quote=True)}">'
            for key, value in (data.get("refresh_parameters") or {}).items()
        )
        toolbar += (
            f'<form method="get" action="{escape(str(data.get("cases_href") or "/revenue/cases"), quote=True)}" class="revenue-refresh-form">'
            f'{refresh_fields}<input type="hidden" name="refresh" value="1">'
            '<button type="submit" class="secondary">刷新／同步</button>'
            '<small>从学生档案读取最新姓名和财务数据</small></form>'
        )
        if data.get("refreshed"):
            toolbar += '<p role="status">已从学生档案读取最新姓名和财务数据。</p>'
    else:
        results = table
        toolbar = (
            f'<div class="revenue-panel-toolbar"><h2>{escape(str(data["title"]))}</h2>'
            f'<nav class="revenue-filters" aria-label="筛选">{filters}</nav></div>{contract_search}'
        )
    list_label = ' aria-label="学生档案列表"' if case_list else ""
    list_panel = (
        f'<section class="revenue-panel revenue-list-panel"{list_label}>'
        f'{toolbar}{results}{paging}</section>'
        if not (not mobile and student_context and data.get("name") == "billing") else ""
    )
    stylesheet = f"/assets/revenue.css?v={ASSET_VERSION}" if case_list else "/assets/revenue.css"
    return f"""
    <link rel="stylesheet" href="{stylesheet}">
    {collection_assets}
    <script src="/assets/revenue-payment.js?v=20261210b" defer></script>
    <main class="revenue-workspace revenue-workspace-page{mobile_variant}" data-revenue-schema="{escape(str(data['schema_version']))}" data-revenue-workspace="{escape(str(data['name']), quote=True)}">
      {breadcrumb}
      <header class="revenue-page-heading">
        <div><span class="revenue-eyebrow">{access_badge}</span><h1>{escape(str(data['title']))}</h1><p>{escape(str(data['description']))}</p></div>
        <a class="revenue-back-link" href="{escape(back_href, quote=True)}">{escape(back_label)}</a>
      </header>
      <nav class="revenue-tabs" aria-label="收入与佣金工作区">{_workspace_tabs(data.get('tabs') or [])}</nav>
      {school_list}
      {coverage}
      {student_detail}
      {_client_cash_summary(data.get('cash_summary'), str(student_context.get('billing_href') or '/revenue/billing'), str(data.get('active_filter') or 'all'))}
      {list_panel}
      {action_content}
      <input type="hidden" name="csrf" value="{escape(str(csrf), quote=True)}">
    </main>"""


def _school_student_status(state):
    labels = {"historical": "历史入学", "current": "当前入学", "eligible": "可申领",
              "claimed": "已申领", "blocked": "待补资料", "review": "凭证待核对"}
    return f'<span class="revenue-student-status revenue-student-status--{state}">{labels[state]}</span>'


def _render_school_student_history(student_history, claim_history):
    def student_link(row):
        student_id = row["student_id"]
        return (f'<a href="/students/{quote(student_id, safe="")}">{escape(row["student_name"])}</a>'
                f' <small>{escape(student_id)}</small>')

    relation_statuses = {
        -1: "待入学",
        0: "有 Offer 记录 · 待确认入学",
        1: _school_student_status("historical"),
        2: _school_student_status("current") + " · 暂无可复核的佣金项目",
    }
    related_rows = "".join(
        f'<li>{student_link(row)} · {relation_statuses[row["accepted"]]}</li>'
        for row in student_history
    )
    claim_statuses = {"issued": _school_student_status("claimed"), "draft": "申领草稿", "cancelled": "已取消"}
    claim_rows = "".join(
        f'<li>{student_link(row)} · {escape(row["claim_number"])} · {escape(row["claim_date"])}'
        f' · {claim_statuses.get(row["status"], "待核对")}</li>' for row in claim_history
    )
    return f"""<div class="school-claim-history"><section class="invoice-composer-card"><h3>其他关联学生与历史入学</h3>
      {f"<ul>{related_rows}</ul>" if related_rows else "<p>暂无其他关联学生。</p>"}</section>
      <section class="invoice-composer-card"><h3>申领记录</h3>
      {f"<ul>{claim_rows}</ul>" if claim_rows else "<p>暂无申领记录。</p>"}</section></div>"""


def render_school_claim_candidates(schools, school_id, rows, csrf, *, selection=None, confirmed=False,
                                   can_generate=False, simulation=True, finance_entity_id=None,
                                   student_history=(), claim_history=()):
    from ui import ASSET_VERSION

    route = "/revenue/school-commission-candidates"
    mode_label = "隔离测试 · 管理员" if simulation else "学校佣金 · 管理员"
    title = "复核所选学生" if selection and not confirmed else "学校佣金申领清单"
    school = escape(schools[school_id]) if school_id else "请选择学校"
    school_links = "".join(
        f'<li><a href="{route}?school_id={key}"{" aria-current=page" if key == school_id else ""}>{escape(name)}</a></li>'
        for key, name in schools.items()
    )
    school_display = (f'<strong>{school}</strong>' if selection or not schools else
                      f'<details><summary>{school}</summary><ul>{school_links}</ul></details>')
    contract_href = "/revenue/contracts" + (f"?school_id={int(school_id)}" if school_id else "")
    finance_link = (
        f'<a href="/revenue/commission-invoice-templates?entity_id={int(finance_entity_id)}#invoice-finance-profile">'
        '发票财务资料</a>' if finance_entity_id else ""
    )
    school_actions = (
        f'<span>已选 {len(selection["rows"])} 项</span>' if selection else
        f'<a href="{contract_href}#school-commission-contracts">学校合同与规则</a>{finance_link}'
    )
    table_rows = []
    evidence_rows = []
    has_eligible = False
    for row in selection["rows"] if selection else rows:
        forecast = row["forecast"]
        uid = escape(row["component_uid"], quote=True)
        student = escape(row["student_name"])
        reason = " ".join(row["reasons"])
        recorded = row.get("recorded_commission")
        amounts = recorded or row.get("invoice_amounts", forecast)
        if selection:
            pick = "已选"
            status = "清单已确认" if confirmed else _school_student_status("review")
            links = "".join(
                f'<a href="/revenue/documents/{quote(doc["document_uid"], safe="")}/view" target="_blank" rel="noopener">'
                f'{escape(doc["label"])}<small>{escape(doc["filename"] or "查看凭证")}</small></a>'
                for doc in row["evidence"]
            )
            evidence_rows.append(f'<li><strong>{student}</strong><div>{links or "本规则无需额外凭证。"}</div></li>')
        elif reason:
            pick = f'<input type="checkbox" disabled aria-label="{student}暂不能申领">'
            state = "claimed" if row.get("already_claimed") else "blocked"
            status = f'{_school_student_status(state)}<small class="school-claim-reason">{escape(reason)}</small>'
        else:
            has_eligible = True
            pick = (f'<input type="checkbox" name="components" value="{uid}" aria-label="勾选{student}"'
                    f' data-claim-net="{int(amounts["net_cents"])}" data-claim-gst="{int(amounts["gst_cents"])}"'
                    f' data-claim-gross="{int(amounts["gross_cents"])}">')
            status = _school_student_status("eligible")
        if forecast:
            day = escape(forecast["commencement"]["actual_commencement_date"])
            visa = escape(forecast["visa"].get("subclass") or "—")
            tuition = _aud_money(forecast["tuition"]["tuition_cents"])
            rule = f'V{int(forecast["rule"]["version_no"])} · {forecast["tier"]["rate_basis_points"] / 100:g}%'
            net, gst, gross = (_aud_money(amounts[key]) for key in ("net_cents", "gst_cents", "gross_cents"))
        else:
            day = visa = tuition = rule = net = gst = gross = "—"
            if recorded:
                net, gst, gross = (_aud_money(recorded[key]) for key in ("net_cents","gst_cents","gross_cents"))
        amount_label = ("已申领金额" if recorded else "预计金额" if reason and forecast else "")
        amount_note = f"<small>{amount_label}</small>" if amount_label else ""
        table_rows.append(
            f'<tr role="row" class="school-claim-student"><td role="cell" class="school-claim-select">{pick}</td>'
            f'<td role="cell" class="school-claim-name"><a href="{escape(row["href"], quote=True)}">{student}</a>'
            f'<small>{escape(row["student_id"])}</small></td><td role="cell" class="school-claim-status">{status}</td>'
            f'<td role="cell" class="school-claim-start"><span class="school-claim-card-label">实际开学日／签证</span>{day}<small>签证 {visa}</small></td>'
            f'<td role="cell" class="school-claim-tuition"><span class="school-claim-card-label">首年学费</span>{tuition}</td>'
            f'<td role="cell" class="school-claim-rule"><span class="school-claim-card-label">合同与比例</span>{rule}</td>'
            f'<td role="cell" class="school-claim-money school-claim-net"><span class="school-claim-card-label">佣金</span>{net}</td>'
            f'<td role="cell" class="school-claim-money school-claim-gst"><span class="school-claim-card-label">GST</span>{gst}</td>'
            f'<td role="cell" class="school-claim-money school-claim-gross"><span class="school-claim-card-label">含税合计</span><strong>{gross}</strong>{amount_note}</td></tr>'
        )

    legend = " ".join(_school_student_status(state) for state in ("eligible", "blocked", "claimed", "historical"))
    table_title = "核对学生与佣金" if selection else "申领学生"
    empty = "该校暂无已确认入学的学生。" if school_id else "请选择学校，查看可申领及待补资料的学生。"
    table_body = "".join(table_rows) or f'<tr role="row"><td role="cell" colspan="9">{empty}</td></tr>'
    table = f"""<section class="invoice-composer-card school-claim-table">
      <div class="invoice-composer-heading"><h2>{table_title}</h2>{f'<div class="school-claim-legend">{legend}</div>' if not selection else ""}</div>
      <div class="revenue-table-scroll"><table role="table"><thead role="rowgroup"><tr role="row">
        <th role="columnheader" scope="col">选择</th><th role="columnheader" scope="col">学生／入学项目</th><th role="columnheader" scope="col">申领状态</th>
        <th role="columnheader" scope="col">实际开学日／签证</th><th role="columnheader" scope="col">首年学费</th><th role="columnheader" scope="col">合同与比例</th>
        <th role="columnheader" scope="col" class="school-claim-money">佣金</th><th role="columnheader" scope="col" class="school-claim-money">GST</th>
        <th role="columnheader" scope="col" class="school-claim-money">含税合计</th>
      </tr></thead><tbody role="rowgroup">{table_body}</tbody></table></div>
    </section>"""
    security = (f'<input type="hidden" name="csrf" value="{escape(csrf, quote=True)}">'
                f'<input type="hidden" name="school_id" value="{school_id or ""}">')
    totals = selection or {"net_cents": 0, "gst_cents": 0, "gross_cents": 0}
    count = len(selection["rows"]) if selection else 0
    totals_markup = "".join(
        f'<div><dt>{label}</dt><dd data-school-claim-total="{key}">{_aud_money(totals[key]).replace("AUD $", "A$")}</dd></div>'
        for key, label in (("net_cents", "佣金小计"), ("gst_cents", "GST"), ("gross_cents", "含税合计"))
    )
    summary = (f'<dl class="school-claim-totals" aria-live="polite"><div><dt>已选项目</dt>'
               f'<dd data-school-claim-count>{count} 项</dd></div>{totals_markup}</dl>')
    back = f'<a href="{route}?school_id={school_id}">返回学校清单</a>'
    if selection:
        proofs = f'<section class="invoice-composer-card school-claim-proofs"><h2>逐项核对申领凭证</h2><ul>{"".join(evidence_rows)}</ul></section>'
        if confirmed:
            content = f'{table}{proofs}<div class="invoice-composer-actions">{summary}{back}</div>'
        else:
            selected = "".join(
                f'<input type="hidden" name="components" value="{escape(uid, quote=True)}">'
                f'<input type="hidden" name="revision_{escape(uid, quote=True)}" value="{escape(revision, quote=True)}">'
                for uid, revision in selection["row_digests"].items()
            )
            confirm_label = "确认并生成发票草稿" if can_generate else "确认清单"
            gst_controls = gst_hook = gst_script = ""
            if "gst_mode" in selection:
                from revenue.money import INVOICE_GST_OPTIONS

                options = "".join(
                    f'<label><input type="radio" name="gst_mode" value="{value}"'
                    f'{" checked" if value == selection["gst_mode"] else ""}> {label}</label>'
                    for value, label in INVOICE_GST_OPTIONS
                )
                gst_hook = ' data-commission-gst-review'
                gst_controls = f"""<section class="invoice-composer-card">
                  <fieldset><legend>本张发票的 GST</legend>{options}</fieldset>
                  <button type="submit" formaction="{route}/review" formnovalidate data-gst-recalculate>更新金额</button>
                </section>"""
                gst_script = f'<script src="/assets/commission-gst-review.js?v={ASSET_VERSION}" defer></script>'
            content = f"""{table}{proofs}
              <form method="post" action="{route}/confirm"{gst_hook}>
                {security}{selected}{gst_controls}
                <input type="hidden" name="preview_digest" value="{escape(selection["digest"], quote=True)}">
                <section class="invoice-composer-card">
                  <h2>确认申领</h2><label><input type="checkbox" name="reviewed" value="1" required>
                    已核对所选学生的申领凭证及合同要求的招募条件</label>
                </section>
                <div class="invoice-composer-actions">{summary}<div class="invoice-composer-buttons">
                  {back}<button class="primary" type="submit">{confirm_label}</button></div></div>
              </form>{gst_script}"""
    else:
        button = f'<button class="primary" type="submit"{" disabled" if not has_eligible else ""}>复核所选学生</button>'
        history = _render_school_student_history(student_history, claim_history) if school_id else ""
        content = f"""<form method="post" action="{route}/review" data-school-claim-picker>
          {security}{table}{history}
          <div class="invoice-composer-actions">{summary}{button}</div>
        </form>"""
    return f"""<link rel="stylesheet" href="/assets/revenue.css?v={ASSET_VERSION}">
      <main class="invoice-composer invoice-layout-v4 school-claim-workspace">
        <header class="invoice-composer-title"><div>
          <p>收入与佣金 / {mode_label}</p><h1>{title}</h1>
        </div><a href="/revenue">返回收入与佣金</a></header>
        <section class="school-claim-school"><div><span class="invoice-field-label">当前学校</span>{school_display}</div>
          <div class="invoice-composer-buttons">{school_actions}</div></section>
        {content}
        <script src="/assets/school-claim-workspace.js?v={ASSET_VERSION}" defer></script>
      </main>"""


def render_school_claim_draft(batch, draft, csrf, token, *, simulation=True, allow_issue=False):
    from revenue.school_invoice_views import render_school_invoice_preview

    composer_href = "/revenue/school-commission-invoices?" + urlencode({
        "entity_id": draft["entity_id"], "claims": ",".join(draft["claim_uids"]),
    })
    previews = ""
    if len(batch["claims"]) > 1:
        previews = "".join(
            f'<form method="post" action="/revenue/school-commission-invoices/preview">'
            f'{_hidden_security(csrf, token, "school-claim-preview")}'
            f'<input type="hidden" name="entity_id" value="{int(batch["entity_id"])}">'
            f'<input type="hidden" name="claim_uids" value="{escape(row["uid"], quote=True)}">'
            f'<button type="submit">预览单开 · {escape(row["student_name"])}</button></form>'
            for row in batch["claims"]
        )
    return f"""<link rel="stylesheet" href="/assets/revenue.css">
      <main class="revenue-workspace">
      {render_school_invoice_preview(draft, csrf, token, simulation=simulation, allow_issue=allow_issue)}
      <section class="revenue-panel">
        {previews}
        <a class="button-link primary" href="{escape(composer_href, quote=True)}">继续编辑 Invoice / 加手工明细</a>
        <a href="/revenue/school-commission-candidates?school_id={int(batch["school_id"])}">返回学校清单</a>
      </section></main>"""


def render_toorak_forecast_preview(preview, csrf, token, confirm_other):
    case_url = "/revenue/cases/" + quote(preview["case_uid"], safe="")
    component = escape(preview["component_uid"], quote=True)
    digest = escape(preview["digest"], quote=True)
    tier = preview["tier"]
    basis = "首年本地学费" if tier["tuition_kind"] == "local" else "首年国际学费"
    visa = preview["visa"]
    tuition = preview["tuition"]
    rule = preview["rule"]
    visa_line = ""
    if visa:
        visa_source = visa["document_id"] or visa["record_id"]
        visa_line = f'<p>签证 Subclass {escape(visa["subclass"])} · 批签证据编号 {int(visa_source)}</p>'
    return f"""<section class="revenue-panel">
      <h2>{escape(preview["school"])} · 学生预计佣金</h2>
      <p>学生 {escape(preview["student_id"])} · 实际开学日 {escape(preview["commencement"]["actual_commencement_date"])}</p>
      {visa_line}
      <p>{basis} {_aud_money(tuition["tuition_cents"])} · 学费证据编号 {int(tuition["evidence_document_id"])}</p>
      <p>合同 V{int(rule["version_no"])} · {escape(rule["effective_from"])} 至 {escape(rule["effective_to"])}
         · {escape(tier["source"])} · {tier["rate_basis_points"] / 100:g}%</p>
      <p>净佣金 {_aud_money(preview["net_cents"])} · GST {_aud_money(preview["gst_cents"])}
         · 含税 {_aud_money(preview["gross_cents"])}</p>
      <form method="post" action="{case_url}/toorak-forecast/save">
        {_hidden_security(csrf, token, "toorak-forecast-save")}
        <input type="hidden" name="component_uid" value="{component}">
        <input type="hidden" name="preview_digest" value="{digest}">
        <input type="hidden" name="confirm_other" value="{int(confirm_other)}">
        <button class="primary" type="submit">保存预计佣金</button>
      </form><a href="{case_url}">返回学生业务档案</a>
    </section>"""


def render_toorak_claim_preview(data, csrf, token, *, simulation=True):
    path = "/revenue/cases/" + quote(data["case_uid"],safe="")
    def evidence_value(item):
        return str(item.get("document_uid") or item["student_document_id"])

    evidence = "".join(
        f'<li>{escape(item["label"])} · {escape(item["filename"])} · {escape(evidence_value(item))}</li>'
        for item in data["evidence"]
    )
    keys = ("agent_document_id","enrolment_document_id","payment_document_id")
    hidden = "".join(
        f'<input type="hidden" name="{item.get("field",key)}" value="{escape(evidence_value(item),quote=True)}">'
        for key,item in zip(keys,data["evidence"])
    )
    claim_label = "内部测试 Claim" if simulation else "内部 Claim"
    recruited = "configured_rule" if data.get("school_commission_configurable") else "agent_named"
    title = "学校佣金" if data.get("school_commission_configurable") else "Toorak College"
    return f"""<section class="revenue-panel"><h2>{title} · 内部 Claim 核对</h2>
      <p>学生 {escape(data["student_id"])} · 开学 {escape(data["commencement"]["actual_commencement_date"])}</p>
      <ul>{evidence}</ul>
      <p>净佣金 {_aud_money(data["net_cents"])} · GST {_aud_money(data["gst_cents"])}
         · 含税 {_aud_money(data["gross_cents"])}</p>
      <p>{claim_label}。学校收到有效发票后才开始计算付款期限。</p>
      <form method="post" action="{path}/toorak-claim/issue">
        {_hidden_security(csrf,token,"toorak-claim-issue")}{hidden}
        <input type="hidden" name="line_uid" value="{escape(data["line_uid"],quote=True)}">
        <input type="hidden" name="preview_digest" value="{escape(data["digest"],quote=True)}">
        <input type="hidden" name="recruited" value="{recruited}">
        <input type="hidden" name="reviewed" value="1">
        <button class="primary" type="submit">确认并签发内部 Claim</button>
      </form><a href="{path}">返回学生业务档案</a>
    </section>"""


def _toorak_settlement_controls(line, path, csrf, token, *, allow_actions=True, managed_cash=False):
    data = line.get("settlement")
    if not data:
        return ""
    delivery = data["delivery"]
    reconciliation = data["reconciliation"]
    if data.get("has_correction"):
        from revenue.school_invoice_corrections import href

        url = escape(href(line["invoice_uid"]),quote=True)
        return f'<p>发票已有更正 · <a href="{url}">查看更正与到账记录</a></p>'
    uid = escape(line["invoice_uid"],quote=True)
    hidden = f'<input type="hidden" name="invoice_uid" value="{uid}">'
    status = {"unpaid":"未收款","partial":"部分收款","awaiting_reconciliation":"已收清，待核销",
              "reconciled":"已核销"}[data["status"]]
    timing = {"late":"逾期后收清","due_day":"到期当天收清","early":"到期前收清",
              "overdue":"逾期未收清"}.get(data["timing"],"")
    received = escape(delivery["received_on"]) if delivery else "待确认"
    due = escape(data.get("due_date") or (delivery["due_date"] if delivery else "待确认"))
    term = ""
    if delivery:
        days = delivery.get("term_days",30)
        term = " · 立即到期" if days == 0 else f" · 付款期限 {int(days)} 天"
    allocation_inputs = ""
    if len(line.get("lines", [])) > 1:
        allocation_inputs = "".join(
            f'<label>{escape(item["student_id"])} · {escape(item["claim_number"])} · 未收 '
            f'{_aud_money(item["outstanding_cents"])}<input name="allocation_{escape(item["invoice_line_uid"],quote=True)}" '
            f'inputmode="decimal" placeholder="0.00" {"disabled" if item["outstanding_cents"]==0 else ""}></label>'
            for item in line["lines"]
        )
    by_id = {item["invoice_line_id"]:item["student_id"] for item in line.get("lines", [])}
    evidence_link = ""
    if delivery:
        evidence_link = f' · <a href="/revenue/documents/{quote(delivery["document_uid"],safe="")}/download">收件凭证</a>'
    def payment_receipt(payment):
        from revenue.school_commission_settlement import EVIDENCE
        from revenue.school_commission_settlement_views import href

        document = payment["document_uid"]
        source = (href("invoice",line["invoice_uid"],evidence=document) if payment.get("document_kind")==EVIDENCE
                  else f'/revenue/documents/{quote(document,safe="")}/download')
        return (f'<li>{escape(payment["received_date"])} · {escape(payment["external_reference"])} · '
                f'{_aud_money(payment["invoice_cents"])} · {escape(by_id.get(payment.get("invoice_line_id"),""))} '
                f'<a href="{escape(source,quote=True)}">汇款凭证</a></li>')
    payments = "".join(payment_receipt(payment) for payment in data["payments"] if payment["document_uid"])
    action = ""
    evidence_input = '<label>PDF 凭证<input type="file" name="settlement_evidence" accept=".pdf,application/pdf" required></label>'
    fixed_term = line.get("payment_days")
    term_options = ((0,"立即到期"),(7,"7 天"),(15,"15 天"),(30,"30 天"))
    options = "".join(
        f'<option value="{days}"{" selected" if days==(30 if fixed_term is None else fixed_term) else ""}>{label}</option>'
        for days,label in term_options if fixed_term is None or fixed_term==days
    )
    if not delivery:
        action = f"""<form method="post" action="{path}/delivery" enctype="multipart/form-data" class="revenue-action-form">
          {_hidden_security(csrf,token,"toorak-delivery")}{hidden}
          <label>学校收到有效发票日期<input type="date" name="received_on" required></label>
          <label>付款期限<select name="term_days" required>{options}</select></label>{evidence_input}
          <button class="primary" type="submit">确认学校收件</button></form>"""
    elif managed_cash:
        action = ""
        if reconciliation:
            action = (f'<p>核销记录 {escape(reconciliation["uid"])} · '
                      f'{escape(reconciliation["confirmed_at"])}</p>')
    elif data["outstanding_cents"]>0 and not reconciliation:
        action = f"""<form method="post" action="{path}/payment" enctype="multipart/form-data" class="revenue-action-form">
          {_hidden_security(csrf,token,"toorak-school-payment")}{hidden}
          <label>学校到账日<input type="date" name="received_on" required></label>
          <label>到账金额（AUD）<input name="amount_aud" inputmode="decimal" required></label>
          <label>银行流水参考号<input name="bank_reference" maxlength="100" required></label>{allocation_inputs}{evidence_input}
          <button class="primary" type="submit">登记学校到账</button></form>"""
    elif not reconciliation:
        action = f"""<form method="post" action="{path}/reconcile" class="revenue-action-form">
          {_hidden_security(csrf,token,"toorak-reconcile")}{hidden}
          <label><input type="checkbox" name="reviewed" value="1" required>已核对发票与全部学校银行流水</label>
          <button class="primary" type="submit">确认最终核销</button></form>"""
    else:
        action = (f'<p>核销记录 {escape(reconciliation["uid"])} · 管理员 #{int(reconciliation["confirmed_by"])}'
                  f' · {escape(reconciliation["confirmed_at"])}</p>')
    if managed_cash and allow_actions:
        from revenue.school_commission_settlement_views import link

        action += link("invoice",line["invoice_uid"])
    return f"""<div class="revenue-panel">
      <p>发票签发日 {escape(line["issue_date"])} · 学校收件日 {received} · 到期日 {due}{term}{evidence_link}</p>
      <p>{status} {timing} · 应收 {_aud_money(line["gross_cents"])}
         · 已收 {_aud_money(data["received_cents"])} · 未收 {_aud_money(data["outstanding_cents"])}</p>
      <ul>{payments}</ul>{action if allow_actions or reconciliation else ""}
    </div>"""


def _toorak_claim_controls(data, csrf, token):
    claim = data.get("toorak_claim")
    if not claim or not data.get("can_administer"):
        return ""
    path = "/revenue/cases/" + quote(data["case"]["uid"],safe="") + "/toorak-claim"
    fields = {}
    for field in claim["fields"]:
        options = "".join(f'<option value="{escape(str(doc["id"]),quote=True)}">{escape(doc["original_name"])}</option>'
                          for doc in field["options"])
        fields[field["name"]] = (f'<label>{escape(field["label"])}<select name="{field["name"]}" required>'
                                 f'<option value="">请选择证据</option>{options}</select></label>')
    blocks = []
    simulation = data.get("school_commission_simulation",True)
    invoice_label = "测试佣金发票" if simulation else "佣金发票"
    template_label = "合成测试发票格式" if simulation else "已审批发票模板和财务资料"
    finance_label = "测试财务资料" if simulation else "财务资料"
    for line in claim["lines"]:
        uid = escape(line["uid"],quote=True)
        if line["invoice_document_uid"]:
            document = quote(line["invoice_document_uid"],safe="")
            blocks.append(f'<p>内部 Claim {escape(line["claim_number"])} · {invoice_label} '
                          f'<a href="/revenue/documents/{document}/download">{escape(line["invoice_number"])}</a>'
                          '</p>')
            settlement_path = "/revenue/cases/" + quote(data["case"]["uid"],safe="") + "/toorak-settlement"
            invoice = quote(line["invoice_uid"],safe="")
            if line["grouped_invoice"]:
                blocks.append(f'<p><a href="/revenue/school-commission-invoices?invoice={invoice}">查看合开发票与学校到账</a></p>')
            else:
                blocks.append(_toorak_settlement_controls(
                    line,settlement_path,csrf,token,allow_actions=data.get("school_commission_settlement",True),
                    managed_cash=bool(data.get("school_commission_settlement")),
                ))
        elif line["claim_uid"]:
            blocks.append(f"""<form method="post" action="{path}/invoice" class="revenue-action-form">
              {_hidden_security(csrf,token,"toorak-claim-invoice")}
              <input type="hidden" name="claim_uid" value="{escape(line["claim_uid"],quote=True)}">
              <input type="hidden" name="template_revision" value="{escape(claim["template_revision"],quote=True)}">
              <input type="hidden" name="finance_revision" value="{escape(claim["finance_revision"],quote=True)}">
              <p>模板版本 {escape(claim["template_revision"][-10:] or "默认")} · {finance_label} {escape(claim["finance_revision"][-10:] or "默认占位")}</p>
              <p>内部 Claim {escape(line["claim_number"])} · {_aud_money(line["gross_cents"])}</p>
              <label><input type="checkbox" name="template_confirmed" value="1" required>确认使用{template_label}</label>
              <button class="primary" type="submit">生成{invoice_label}</button></form>""")
        elif line["status"] == "forecast":
            selected_fields = "".join(fields[key] for key in line.get("evidence_field_names",fields) if key in fields)
            recruitment = ('<input type="hidden" name="recruited" value="configured_rule">' if line.get("configurable")
                           else '<label>招募来源<select name="recruited" required><option value="">请选择</option>'
                                '<option value="agent_named">代理招募并提交署名申请</option>'
                                '<option value="direct">学生直接申请</option></select></label>')
            blocks.append(f"""<form method="post" action="{path}/preview" class="revenue-action-form">
              {_hidden_security(csrf,token,"toorak-claim-preview")}
              <input type="hidden" name="line_uid" value="{uid}">
              {selected_fields}{recruitment}
              <label><input type="checkbox" name="reviewed" value="1" required>已按合同核对该学生的申领条件和凭证</label>
              <button class="primary" type="submit">核对申领证据</button></form>""")
    intake = ""
    if data.get("school_commission_formal") and any(line["status"]=="forecast" for line in claim["lines"]):
        categories = "".join(
            f'<option value="{value}">{label}</option>' for value,label in (
                ("ToorakAgentNamedApplication","代理招募及署名申请"),
                ("ToorakEnrolmentConfirmation","学校注册确认"),
                ("ToorakSchoolTuitionPaid","学校课程费实收证据"),
            )
        )
        intake = f"""<form method="post" action="{path}/evidence" enctype="multipart/form-data"
                           class="revenue-action-form">
          {_hidden_security(csrf,token,"toorak-claim-evidence")}
          <label>申领凭证类别<select name="evidence_kind" required>{categories}</select></label>
          <label>PDF 凭证<input type="file" name="claim_evidence" accept=".pdf,application/pdf" required></label>
          <button type="submit">登记申领凭证</button></form>"""
    heading = "<h3>学校佣金测试申领与发票</h3>" if simulation else "<h3>学校佣金申领与发票</h3>"
    return heading + intake + "".join(blocks)


def _school_attendance_panel(operations, csrf, action_token, *, mobile):
    courses = operations.get("school_courses") or []
    if not courses:
        if operations.get("school_cycle"):
            return ('<section class="revenue-panel" id="school-attendance"><h2>学校实际入学</h2>'
                    '<p>待确认。当前申请周期没有可用于确认实际开学的学校课程。</p></section>')
        return ""
    documents = operations.get("attendance_documents") or []
    document_options = "".join(
        f'<option value="{int(doc["id"])}">{escape(str(doc["name"]))}</option>' for doc in documents
    )
    rows = []
    for course in courses:
        uid = str(course["uid"])
        enrolments = course["enrolments"]
        kind = "语言课程" if course["course_kind"] == "language" else "主课程"
        school = escape(str(course["school_name"] or "学校待核对"))
        title = escape(str(course["course_name"] or kind))
        date_label = escape(str(course["actual_commencement_date"] or "待确认"))
        proof_uid = course["proof_uid"]
        proof = (
            f'<a href="/revenue/documents/{escape(str(proof_uid), quote=True)}/view">查看已保存的到校凭证</a>'
            if proof_uid else ""
        )
        form = ""
        coe_document_id = course.get("coe_document_id") if operations.get("can_confirm_coe") else None
        if not mobile and enrolments and (documents or coe_document_id):
            source_field = (
                f'<input type="hidden" name="school_case_uid" value="{escape(str(course["unlinked_case_uid"]), quote=True)}">'
                if course.get("unlinked_case_uid")
                else f'<input type="hidden" name="component_uid" value="{escape(uid, quote=True)}">'
            )
            coe_field = (
                f'<input type="hidden" name="coe_document_id" value="{int(coe_document_id)}">'
                if coe_document_id else ""
            )
            proof_choice = "使用已核对的当前 CoE" if coe_document_id else "请选择"
            proof_required = "" if coe_document_id else " required"
            prefill = escape(str(course["actual_commencement_date"] or course["coe_date"] or ""), quote=True)
            options = "".join(
                f'<option value="{int(row["id"])}">{escape(str(row["year_level_snapshot"] or kind))}'
                f' · 入读记录起始 {escape(str(row["start_date"]))} · #{int(row["id"])}</option>'
                for row in enrolments
            )
            grades = "".join(
                f'<input type="hidden" name="grade_{int(row["id"])}" '
                f'value="{escape(str(row["year_level_snapshot"] or ""), quote=True)}">'
                for row in enrolments
            )
            form = f"""
              <form method="post" action="/revenue/cases/commencement" class="revenue-action-form">
                {_hidden_security(csrf, action_token, "school-commencement-" + uid)}
                {source_field}{coe_field}{grades}
                <label>已确认的学校入读记录<select name="school_enrolment_id" required>
                  <option value="">请选择</option>{options}</select></label>
                <label>实际开学日<input name="actual_commencement_date" type="date" value="{prefill}" required></label>
                <label>入学凭证<select name="student_document_id"{proof_required}>
                  <option value="">{proof_choice}</option>{document_options}</select></label>
                <label><input type="checkbox" name="attendance_verified" value="1" required>
                  已核对学生、学校、课程和入学日期，年级按可核实记录使用</label>
                <button type="submit" class="primary">确认实际入学</button>
              </form>"""
        elif not course["actual_commencement_date"]:
            if not enrolments:
                form = "<p>待核对《管理入读学校》里的学校、课程、申请周期、起始日期和年级。</p>"
            elif not documents:
                form = "<p>待补资料。请在学生档案上传可证明实际到校的学校确认信。</p>"
        grade = next((row["year_level_snapshot"] for row in enrolments
                      if row["id"] == course["school_enrolment_id"]), None)
        grades = f' · 年级 {escape(str(grade))}' if grade else ""
        rows.append(f"""
          <article><h3>{school} · {title}{grades}</h3>
            <p>预计开学（Offer）{escape(str(course["expected_date"] or "—"))}
              · CoE 开学 {escape(str(course["coe_date"] or "—"))}
              · 实际开学 {date_label}</p>
            {proof}{form}
          </article>""")
    return '<section class="revenue-panel" id="school-attendance"><h2>学校实际入学</h2>' + "".join(rows) + "</section>"


def render_revenue_case_workbench(
    data: dict, csrf: str = "", action_token: str = "", mobile: bool = False
) -> str:
    def render_value(value) -> str:
        if value is None or value == "":
            return "—"
        return escape(str(value))

    def case_section(key: str, title: str, content: str) -> str:
        return (
            f'<section class="revenue-panel revenue-case-section" id="revenue-case-{escape(key, quote=True)}">'
            f'<div class="revenue-panel-heading"><h2>{escape(title)}</h2></div>{content}</section>'
        )

    def definition_list(items: list[tuple[str, str]]) -> str:
        return '<dl class="revenue-case-record">' + "".join(
            f'<div><dt>{escape(label)}</dt><dd>{value}</dd></div>'
            for label, value in items
        ) + '</dl>'

    def student_application_content() -> str:
        summary = data.get("business_summary") or {}
        contract = data.get("contract_summary") or {}
        fields = [
            ("学生", render_value(summary.get("student_name"))),
            ("学生编号", render_value(summary.get("student_id"))),
            ("申请周期", render_value(summary.get("application_cycle"))),
            ("业务类型", render_value(summary.get("business_type"))),
            ("当前学校 / 目标学校", render_value(summary.get("institution"))),
            ("入学期", render_value(summary.get("intake"))),
            ("服务合同", render_value(contract.get("status_label"))),
            ("合同签署完成时间", render_value(contract.get("fully_executed_display"))),
            ("档案状态", render_value(summary.get("case_status"))),
        ]
        return definition_list(fields)

    def client_billing_content() -> str:
        cards = []
        if data.get("pending_guardian"):
            name = escape(data["pending_guardian"])
            cards.append(
                '<article class="revenue-billing-card">'
                f'<h3>{name} · 590 陪读签证服务费</h3>'
                '<p>正式转学周期建立后核对收费。</p></article>'
            )
        for item in data.get("client_billing_summary") or []:
            add_payment = ""
            if not mobile and data.get("can_record_client_payment") and not item.get("allocation_pending") and int(item.get("outstanding_base_cents") or 0) > 0:
                action = data.get("client_payment_action") or {}
                options = [{**option, "selected": True} for option in action.get("payment_options", [])
                           if option["fee_item_uid"] == item.get("fee_item_uid")]
                form = _render_client_payment_form(options, action.get("payment_methods", []),
                    csrf, action_token, "", action.get("payment_action", ""), compact=True)
                if form:
                    add_payment = ('<details class="revenue-inline-collection">'
                        '<summary class="revenue-primary-link">+ 添加收款记录</summary>'
                        f'{form}</details>')
            correction = ""
            if not mobile and data.get("can_correct_university_fee") and item.get("can_correct_service_fee"):
                fee_uid = escape(str(item["fee_item_uid"]), quote=True)
                case_uid = quote(str(data["case"]["uid"]), safe="")
                correction = f"""
                  <details class="revenue-inline-collection">
                    <summary>更正合同服务费</summary>
                    <form class="revenue-action-form" method="post"
                          action="/revenue/cases/{case_uid}/billing/correct-service-fee">
                      {_hidden_security(csrf, action_token, f'correct-fee-{fee_uid}')}
                      <input type="hidden" name="fee_item_uid" value="{fee_uid}">
                      <input type="hidden" name="expected_base_cents" value="{int(item['final_base_cents'])}">
                      <label>更正后服务费（AUD）<input name="new_base_aud" inputmode="decimal" required></label>
                      <label>更正原因及合同依据<input name="reason" maxlength="600" required></label>
                      <label><input type="checkbox" name="confirmed" value="1" required>已核对合同与收款记录</label>
                      <button class="primary" type="submit">保存服务费更正</button>
                    </form>
                  </details>"""
            def billing_money(key):
                return "待核对" if item.get("allocation_pending") else _aud_money(int(item.get(key) or 0))
            status = str(item.get("payment_status") or "待收款")
            refunded_base, refunded_gst = item.get("refunded_base_cents", 0), item.get("refunded_gst_cents", 0)
            net = ""
            if refunded_base or refunded_gst:
                net = (
                    f'<div><dt>净收基础费</dt><dd>{_aud_money(item["base_received_cents"] - refunded_base)}</dd></div>'
                    f'<div><dt>净收 GST</dt><dd>{_aud_money(item["gst_collected_cents"] - refunded_gst)}</dd></div>'
                )
            fee_label = "签证服务费" if item.get("is_approved_visa_fee") else "基础服务费"
            received_field = "" if item.get("hide_base_balances") else (
                f'<div><dt>{fee_label}已收</dt><dd>{billing_money("base_received_cents")}</dd></div>'
            )
            outstanding_field = "" if item.get("hide_base_balances") else (
                f'<div class="is-outstanding"><dt>未收{fee_label}</dt><dd>{billing_money("outstanding_base_cents")}</dd></div>'
            )
            cards.append(
                '<article class="revenue-billing-card">'
                f'<header><div><span class="revenue-eyebrow">{fee_label}</span><h3>{escape(str(item.get("description") or fee_label))}</h3></div>'
                f'{_payment_status_badge(status)}</header>'
                '<dl class="revenue-money-summary">'
                f'<div><dt>{fee_label}</dt><dd>{_aud_money(int(item.get("final_base_cents") or 0))}</dd></div>'
                f'{received_field}'
                f'<div><dt>GST 已收</dt><dd>{billing_money("gst_collected_cents")}</dd></div>'
                f'{net}{outstanding_field}'
                f'</dl>{add_payment}{correction}</article>'
            )
        from revenue.historical_receipts import service_label
        for record in data.get("historical_collections") or []:
            if record["status"] != "draft" or not record.get("service_subject"):
                continue
            label = escape(service_label(record))
            amount = record.get("agreed_aud_cents")
            if amount is not None and not record["claimed_received"]:
                status = "历史应收 · " + _aud_money(amount)
            elif record["service_kind"] == "guardian_590" and amount is None:
                status = "历史收款及退款待补"
            else:
                continue
            anchor = escape(record["uid"], quote=True)
            cards.append('<article class="revenue-billing-card">'
                         f'<h3>{label}</h3><p>{status}</p>'
                         f'<a href="#historical-payment-{anchor}">查看收款与退款记录</a></article>')
        if cards:
            if not mobile and data.get("can_record_historical_receipts", data.get("can_administer", False)):
                from revenue.historical_receipt_views import _editor
                entry = data.get("collection_entry") or {}
                if entry.get("available") and entry.get("cycles"):
                    cards.append(_editor(entry, csrf, action_token, new_label="添加收款记录（补录其他历史收款）", compact=True,
                                         case_uid=(data.get("case") or {}).get("uid")))
            return "".join(cards)
        status = (data.get("business_summary") or {}).get("billing_status") or "待核实（未建立收费项目）"
        pending = f'<p class="revenue-empty">收费状态：{escape(str(status))}。暂无普通收费项目。</p>'
        if mobile or not data.get("can_record_historical_receipts", data.get("can_administer", False)):
            return pending
        from revenue.historical_receipt_views import _editor
        entry = data.get("collection_entry") or {}
        if entry.get("available") and entry.get("cycles"):
            pending += _editor(entry, csrf, action_token, new_label="添加收款记录", compact=True,
                               case_uid=(data.get("case") or {}).get("uid"))
        return pending

    def payment_receipt_content() -> str:
        from revenue.historical_receipt_views import case_payment_controls, case_payment_facts
        from revenue.historical_receipts import service_label

        payment_cards = []
        case_uid = (data.get("case") or {}).get("uid")
        refund_action = f"/revenue/cases/{quote(str(case_uid), safe='')}/billing/refund" if case_uid else ""
        payment_action = f"/revenue/cases/{quote(str(case_uid), safe='')}/billing/payment" if case_uid else ""
        history = {item["payment_uid"]: item for item in data.get("payment_history") or []}
        options = data.get("combined_collection_options") or {}
        groups = {}
        for group in data.get("combined_collection_groups") or []:
            source_uid, supplement_uid = group["source_payment_uid"], group["supplementary_payment_uid"]
            if source_uid in history and supplement_uid in history:
                groups[source_uid] = groups[supplement_uid] = group

        def evidence_link(item):
            url = item.get("evidence_view_url")
            return f'<a href="{escape(str(url), quote=True)}">查看付款凭证</a>' if url else "—"

        def entry(item, *, part_of_combined=False):
            receipt = (
                f'<a href="{escape(str(item["receipt_view_url"]), quote=True)}">{escape(str(item.get("receipt_number") or "查看收据"))}</a>'
                if item.get("receipt_view_url") else "待生成"
            )
            visa_identity = [
                (label, render_value(item[key]))
                for label, key in (("申请人", "visa_applicant_name"), ("签证类别", "visa_category"))
                if item.get(key)
            ]
            refund_controls = _client_refund_controls(
                item, refund_action, csrf, action_token,
                can_record=bool(refund_action) and not mobile and bool(data.get("can_record_client_refund", data.get("can_administer", True))),
            )
            receipt_context = [] if part_of_combined else [
                ("收款日期", render_value(item.get("date_display"))),
                ("付款方式", render_value(item.get("method_label"))),
                ("付款凭证", evidence_link(item)),
            ]
            combine_form = ""
            target_options = options.get(item["payment_uid"])
            if target_options and payment_action and not mobile and data.get("can_record_client_payment"):
                combine_form = _combined_collection_form(item, target_options, payment_action, csrf, action_token)
            return '<div class="revenue-payment-entry">' + definition_list(visa_identity + receipt_context + [
                ("本项分配的原币金额" if part_of_combined else "实际到账",
                 _currency_money(str(item.get("currency_code") or "AUD"), int(item.get("actual_amount_cents") or 0))),
                ("基础服务费已收", _aud_money(int(item.get("allocated_base_cents") or 0))),
                ("GST 已收", _aud_money(int(item.get("gst_cents") or 0))),
                ("收据", receipt),
            ]) + combine_form + refund_controls + "</div>"

        shown = set()
        for uid, item in history.items():
            if uid not in groups:
                payment_cards.append(entry(item))
                continue
            group = groups[uid]
            source_uid = group["source_payment_uid"]
            if source_uid in shown:
                continue
            shown.add(source_uid)
            source = history[source_uid]
            payment_cards.append(
                '<article class="revenue-payment-entry"><h4>同笔到账合计</h4>'
                + definition_list([
                    ("实际到账", _currency_money(source["currency_code"], group["gross_original_cents"])),
                    ("收款日期", render_value(source.get("date_display"))),
                    ("付款方式", render_value(source.get("method_label"))),
                    ("付款凭证", evidence_link(source)),
                ] + ([("交易单号", render_value(group["transaction_reference"]))] if group.get("transaction_reference") else []))
                + entry(source, part_of_combined=True)
                + entry(history[group["supplementary_payment_uid"]], part_of_combined=True) + '</article>'
            )
        can_record_history = not mobile and data.get(
            "can_record_historical_receipts", data.get("can_administer", False)
        )
        for record in data.get("historical_collections") or []:
            if record["status"] == "cancelled":
                continue
            kind = service_label(record)
            controls = (
                case_payment_controls(record, data.get("collection_entry") or {}, csrf, action_token, case_uid)
                if can_record_history else ""
            )
            refund = record.get("historical_refund")
            review_uid = record.get("uid")
            anchor = f' id="historical-payment-{escape(review_uid, quote=True)}"' if review_uid else ""
            if refund:
                anchor = f' id="payment-{escape(refund["payment_uid"], quote=True)}"'
                controls += _client_refund_controls(refund, refund_action, csrf, action_token, historical=True,
                    can_record=bool(refund_action) and not mobile and bool(data.get("can_record_client_refund")))
            if (record["status"] == "draft" and record["service_kind"] == "guardian_590"
                    and record.get("service_subject") and record.get("agreed_aud_cents") is None):
                controls += '<details class="revenue-refund-history"><summary>退款记录</summary><p>待核对原收款及已退金额、日期和凭证。</p></details>'
            is_receivable = record["status"] == "draft" and not record["claimed_received"] and record.get("agreed_aud_cents")
            title = "历史应收" if is_receivable else "历史收款"
            payment_cards.append(
                f'<article class="revenue-payment-entry"{anchor}>'
                f'<h4>{title} · {escape(kind)}</h4>'
                + definition_list(case_payment_facts(record)) + controls + '</article>'
            )
        return (
            '<div class="revenue-history-group"><h3>收款记录</h3>'
            + ("".join(payment_cards) or '<p class="revenue-empty">暂无收款记录</p>')
            + '</div>'
        )

    def historical_invoice_content() -> str:
        cards = []
        for invoice in data.get("historical_client_invoices") or []:
            url = invoice["original_view_url"]
            original = f'<a href="{escape(url, quote=True)}">查看原件</a>' if url else "未关联原件"
            cards.append(
                '<article class="revenue-payment-entry">'
                f'<h4>{render_value(invoice["invoice_number"])}</h4>'
                + definition_list([
                    ("签发日期", render_value(invoice["issue_date"])),
                    ("票面金额", escape(_currency_money(invoice["currency_code"], invoice["gross_cents"]))),
                    ("状态", "已签发"),
                    ("发票原件", original),
                ])
                + '</article>'
            )
        if not cards:
            return ""
        return '<div class="revenue-history-group"><h3>历史发票</h3>' + "".join(cards) + '</div>'

    def safe_generic_content(section: dict) -> str:
        safe_labels = {
            "component_kind": "入学组成", "source_kind": "权威来源",
            "status": "状态", "authority_level": "权威层级",
            "tuition_authority_level": "学费权威层级", "commission_status": "佣金状态",
            "match_status": "匹配状态", "异常原因": "异常原因", "状态": "状态",
            "说明": "说明", "技术信息": "技术信息", "event_type": "事件类型",
        }
        value_labels = {
            "school": "学校课程", "higher_education": "高等教育课程",
            "package_segment": "课程组合阶段", "school_enrolment": "学校在读记录",
            "final_acceptance": "最终接受记录", "higher_education_application": "高等教育申请",
            "higher_education_package_segment": "高等教育课程组合", "coe_language": "语言课程 COE",
            "official": "正式权威", "manual": "管理员核实", "estimated": "估算",
            "admin_confirmed": "管理员确认", "active": "当前有效", "confirmed": "已确认",
            "open": "待处理", "closed": "已关闭", "accrued": "已计提",
            "eligible": "可申领", "partial": "部分完成", "paid": "已收款",
            "disputed": "有争议", "pending": "待处理", "suggested": "待审核建议",
        }
        cards = []
        for row in section.get("rows") or []:
            items = []
            for key, value in row.items():
                if key not in safe_labels:
                    continue
                if key == "技术信息":
                    shown = f'<small class="revenue-exception-technical">小字技术信息：<code>{render_value(value)}</code></small>'
                else:
                    shown = render_value(value_labels.get(str(value), value))
                items.append((safe_labels[key], shown))
            if items:
                cards.append(definition_list(items))
        return "".join(cards) or '<p class="revenue-empty">暂无记录。</p>'

    contexts = "".join(
        f'<a href="{escape(str(item["href"]), quote=True)}">{escape(str(item["label"]))}</a>'
        for item in data.get("context_links") or []
    )
    def toorak_forecast_controls():
        if mobile or not data.get("can_administer") or not data.get("toorak_forecast_components"):
            return ""
        path = "/revenue/cases/" + quote(data["case"]["uid"], safe="") + "/toorak-forecast/preview"
        controls = []
        for component in data["toorak_forecast_components"]:
            if component["forecast_cents"] is not None:
                label = "预计佣金" if component["commission_status"] == "forecast" else "已有佣金明细"
                controls.append(f'<p>{label} · {_aud_money(component["forecast_cents"])}</p>')
                continue
            uid = escape(component["uid"], quote=True)
            school = component.get("school_name") or "Toorak College"
            visa_confirmation = ""
            if school.strip().casefold()=="toorak college":
                visa_confirmation = ('<label><input type="checkbox" name="confirm_other" value="1">'
                                     '已查验签证原件，确认属于合同所指的其他临时／永久居民签证</label>')
            controls.append(f"""<form method="post" action="{path}" class="revenue-action-form">
              {_hidden_security(csrf, action_token, "toorak-forecast-preview")}
              <input type="hidden" name="component_uid" value="{uid}">
              <p>{escape(school)} · 入学确认 {int(component["final_acceptance_id"])}</p>
              <p>请确认实际开学日，并登记有证据的首年学费（期间 year_1，费用类型 tuition_local 或 tuition_international）。</p>
              {visa_confirmation}
              <button class="primary" type="submit">预览预计佣金</button>
            </form>""")
        return "".join(controls)

    sections = []
    for section in data.get("sections") or []:
        key = str(section["key"])
        if key in {"documents_evidence", "timeline_audit"}:
            continue
        if key == "student_application":
            content = student_application_content()
        elif key == "client_billing":
            content = client_billing_content()
        elif key == "invoice_payment_receipt":
            content = payment_receipt_content() + historical_invoice_content()
        elif key == "direct_commission":
            claim_controls = "" if mobile else _toorak_claim_controls(data, csrf, action_token)
            content = toorak_forecast_controls() + claim_controls + safe_generic_content(section)
        else:
            content = safe_generic_content(section)
        sections.append(case_section(key, str(section["title"]), content))
    actions = ""
    other_operations = ""
    school_attendance = _school_attendance_panel(
        data.get("operations") or {}, csrf, action_token, mobile=mobile,
    )
    if not mobile:
        operations = data.get("operations") or {}
        component_options = "".join(
            f'<option value="{escape(str(item["uid"]), quote=True)}">{escape(str(item["label"]))}</option>'
            for item in operations.get("components") or []
        )
        non_school_options = "".join(
            f'<option value="{escape(str(item["uid"]), quote=True)}">{escape(str(item["label"]))}</option>'
            for item in operations.get("components") or [] if item.get("kind") != "school"
        )
        evidence_options = '<option value="">不关联 Revenue 文件</option>' + "".join(
            f'<option value="{int(item["id"])}">{escape(str(item["label"]))}</option>'
            for item in operations.get("evidence_documents") or []
        )
        other_commencement = f"""
              <form method="post" action="/revenue/cases/commencement" class="revenue-action-form">
                {_hidden_security(csrf, action_token, 'case-commencement')}
                <label>入学组成<select name="component_uid" required>{non_school_options}</select></label>
                <label>实际入学日期<input type="date" name="actual_commencement_date" required></label>
                <label>Revenue 证据文件<select name="evidence_document_id">{evidence_options}</select></label>
                <button type="submit" class="primary">确认实际入学</button>
              </form>
        """ if non_school_options else ""
        if component_options:
            other_operations = f"""
            <details class="revenue-panel revenue-case-secondary-operations">
            <summary>其他学费与入学记录</summary>
            <div class="revenue-case-operation-grid">
              <form method="post" action="/revenue/cases/tuition" class="revenue-action-form">
                {_hidden_security(csrf, action_token, 'case-tuition')}
                <label>入学组成<select name="component_uid" required>{component_options}</select></label>
                <label>学年 / 学期<input name="academic_period" required maxlength="60" placeholder="例如 2027 / Term 1"></label>
                <label>费用组成<input name="fee_component" required maxlength="80" value="tuition"></label>
                <label>学费（整数分）<input type="number" name="tuition_cents" min="0" step="1" required></label>
                <label>权威层级<select name="authority_level" required><option value="official">正式 Offer / Fee Schedule</option><option value="manual">管理员核实</option><option value="estimated">估算</option></select></label>
                <label>权威来源参考<input name="source_reference" required maxlength="160" placeholder="Offer / Fee Schedule 编号"></label>
                <label>Revenue 证据文件<select name="evidence_document_id">{evidence_options}</select></label>
                <button type="submit" class="primary">确认结构化学费</button>
              </form>
              {other_commencement}
            </div></details>"""
        first_year_summary = _first_year_tuition_summary(operations.get("first_year") or [])
        actions = (
            '<section id="revenue-case-actions" class="revenue-panel revenue-case-actions"><div class="revenue-panel-heading">'
            '<h2>收入与佣金操作</h2></div><nav>'
            + "".join(
                f'<a class="revenue-secondary-link" href="{escape(str(item["href"]), quote=True)}">{escape(str(item["label"]))}</a>'
                for item in data.get("actions") or []
            )
            + f"</nav>{first_year_summary}</section>"
        )
    variant = " revenue-case-workbench--mobile" if mobile else ""
    access_badge = "仅限管理员" if data.get("can_administer", True) else "已授权用户"
    surface = "mobile" if mobile else "desktop"
    case_list_href = cases_url(surface)
    home_href = revenue_home_url(surface)
    summary = data.get("business_summary") or {}
    student_id = str(summary.get("student_id") or "—")
    from revenue.historical_receipt_views import render_case_summary
    historical_records = data.get("historical_collections") or []
    history_shown_inline = any(
        record["status"] != "cancelled" for record in historical_records
    ) and any(section["key"] == "invoice_payment_receipt" for section in data.get("sections") or [])
    historical_html = "" if history_shown_inline else render_case_summary(historical_records, student_id, mobile)
    return f"""
    <link rel="stylesheet" href="/assets/revenue.css">
    <link rel="stylesheet" href="/assets/historical-receipts.css?v=20261127b">
    <script src="/assets/historical-receipts.js?v=20261230" defer></script>
    <script src="/assets/revenue-payment.js?v=20261210b" defer></script>
    <main class="revenue-workspace revenue-case-workbench{variant}" data-revenue-schema="{escape(str(data['schema_version']))}">
      <nav class="revenue-breadcrumb" aria-label="面包屑"><a href="{escape(home_href, quote=True)}">收入与佣金</a><span>/</span><a href="{escape(case_list_href, quote=True)}">收费与佣金档案</a></nav>
      <header class="revenue-page-heading revenue-case-identity"><div><span class="revenue-eyebrow">{access_badge}</span><h1>{escape(str(data['title']))}</h1><p><strong>{_student_link(summary)}</strong>{_student_education_badge(summary)}<span>{escape(student_id)}</span></p></div><a class="revenue-back-link" href="{escape(case_list_href, quote=True)}">返回档案列表</a></header>
      <nav class="revenue-case-contexts" aria-label="权威业务上下文">{contexts}</nav>
      {actions}
      {historical_html}
      <div class="revenue-case-sections">{''.join(sections)}</div>
      {school_attendance}{other_operations}
    </main>"""


def load_revenue_dashboard(connection: sqlite3.Connection) -> dict:
    return RevenueReadModels(connection).dashboard()


def render_revenue_initialization_page(data: dict) -> str:
    summary = data["proposal"]["summary"]
    exception_rows = "".join(
        f'<tr><td><strong>{escape(exception_code_label(code))}</strong>'
        f'<small class="revenue-exception-technical">小字技术信息：<code>{escape(str(code))}</code></small></td>'
        f'<td>{int(count)}</td></tr>'
        for code, count in sorted(data.get("exception_counts", {}).items())
    ) or '<tr><td colspan="2" class="revenue-empty">当前接入检查没有待处理事项。</td></tr>'
    return f"""
    <link rel="stylesheet" href="/assets/revenue.css">
    <main class="revenue-workspace" data-revenue-initialization-preview="read-only">
      <nav class="revenue-breadcrumb" aria-label="面包屑"><a href="/revenue">收入与佣金</a><span>/</span><span>系统设置</span><span>/</span><span>数据接入检查</span></nav>
      <header class="revenue-page-heading"><div><span class="revenue-eyebrow">仅限管理员 · 只读</span><h1>收费规则与数据接入检查</h1><p>此页面只生成受控接入检查信息；当前状态不会执行正式初始化、数据接入或收费写入。</p></div><a class="revenue-back-link" href="/revenue">返回收入与佣金</a></header>
      <section class="revenue-metrics" aria-label="收费规则与数据接入摘要">
        <article class="revenue-metric"><span>有效收费规则</span><strong>{int(data['active_fee_rules'])}</strong><small>数据库权威</small></article>
        <article class="revenue-metric"><span>支付方式</span><strong>{int(data['active_payment_methods'])}</strong><small>有效期版本</small></article>
        <article class="revenue-metric"><span>当前在办申请周期</span><strong>{int(summary['active_cycles'])}</strong><small>只读权威来源</small></article>
        <article class="revenue-metric"><span>待建立收费与佣金档案</span><strong>{int(summary['commercial_cases_to_create'])}</strong><small>不含阻塞项</small></article>
        <article class="revenue-metric"><span>待生成收费项目</span><strong>{int(summary['fee_items_to_create'])}</strong><small>尚未开票</small></article>
        <article class="revenue-metric"><span>待生成待处理事项</span><strong>{int(summary['exceptions_to_create'])}</strong><small>需要处理</small></article>
      </section>
      <section class="revenue-dashboard-grid">
        <article class="revenue-panel"><div class="revenue-panel-heading"><div><span class="revenue-eyebrow">受控接入批次</span><h2>接入检查信息</h2></div></div>
          <dl class="revenue-summary-list">
            <div><dt>接入批次编号</dt><dd>{escape(str(data['proposal']['proposal_uid']))}</dd></div>
            <div><dt>批次校验值</dt><dd><code>{escape(str(data['proposal']['proposal_sha256']))}</code></dd></div>
            <div><dt>数据库结构校验值</dt><dd><code>{escape(str(data['proposal']['source']['schema_fingerprint']))}</code></dd></div>
            <div><dt>收费规则校验值</dt><dd><code>{escape(str(data['proposal']['source']['fee_authority_fingerprint']))}</code></dd></div>
            <div><dt>当前状态</dt><dd>等待管理员批准正式接入</dd></div>
          </dl>
        </article>
        <article class="revenue-panel"><div class="revenue-panel-heading"><div><span class="revenue-eyebrow">需要处理</span><h2>待处理事项检查</h2></div></div>
          <div class="revenue-table-scroll"><table><thead><tr><th>业务说明</th><th>数量</th></tr></thead><tbody>{exception_rows}</tbody></table></div>
        </article>
      </section>
      <section class="revenue-panel"><div class="revenue-panel-heading"><div><span class="revenue-eyebrow">禁止自动制造历史财务</span><h2>本接入批次财务边界</h2></div></div>
        <p>历史兼容凭证不自动生成 · 收款 {int(summary['payments_to_create'])} · 收据 {int(summary['receipts_to_create'])} · 佣金申领 {int(summary['claims_to_create'])}</p>
      </section>
    </main>"""


_RECENT_CASE_SORTS = {
    "unpaid": "未付款优先",
    "paid": "已付款优先",
    "recent": "最近更新",
}


def _recent_case_payment_rank(row):
    fees = [row.get(key) or {} for key in ("client_service_fee", "visa_service_fee")]
    has_payment = any(
        fee.get("received_cents", 0) > 0 or fee.get("legacy_gross_received_cents", 0) > 0
        for fee in fees
    )
    has_balance = any(fee.get("outstanding_cents", 0) > 0 for fee in fees)
    if has_balance:
        return 1 if has_payment else 0
    return 2 if has_payment else 3


def _order_recent_revenue_cases(rows, sort):
    # The read model has already selected and ordered the ten newest records.
    # Stable sorting preserves activity order within each payment group.
    if sort == "recent":
        return rows
    if sort == "paid":
        return sorted(rows, key=lambda row: (2, 1, 0, 3)[_recent_case_payment_rank(row)])
    return sorted(rows, key=_recent_case_payment_rank)


def render_revenue_workspace(
    data: dict, csrf: str, mobile: bool = False, *, recent_sort: str = "unpaid",
) -> str:
    def intake_text(row):
        source = row.get("intake_source")
        return escape(f'{row["intake"]}（{source}）' if source else str(row["intake"]))

    def institution_text(row):
        source = row.get("institution_source")
        name = row["institution"]
        return escape(f"{name}（{source}）" if source == "Offer 院校" else str(name))

    def aud(cents):
        amount = _money(cents)
        return "A" + amount.removesuffix(".00")

    def fee_text(fee):
        if fee is None:
            return "尚未创建收费"
        if fee.get("historical_label"):
            return escape(fee["historical_label"])
        received, due = fee["received_cents"], fee["outstanding_cents"]
        gst = fee.get("gst_received_cents", 0)
        amount = f"{aud(received)}（另收 GST {aud(gst)}）" if gst else aud(received)
        if legacy_gross := fee.get("legacy_gross_received_cents"):
            recorded = f"已收 {amount}，另有" if received else ""
            return f"{recorded}旧发票入账 {aud(legacy_gross)}，等核对含税余额"
        if not due:
            return f"已收清 {amount}" if received else "无需收费"
        return f"已收 {amount}，还差 {aud(due)}"

    def fee_with_warning(fee):
        value = fee_text(fee)
        if fee and (fee.get("refunded_base_cents") or fee.get("refunded_gst_cents")):
            base = fee["received_cents"] - fee.get("refunded_base_cents", 0)
            gst = fee.get("gst_received_cents", 0) - fee.get("refunded_gst_cents", 0)
            value += f" · 净收基础费 {aud(base)}"
            if fee.get("gst_received_cents"):
                value += f" · 净收 GST {aud(gst)}"
        if fee and fee.get("historical_note"):
            value += "；历史核对：" + escape(fee["historical_note"])
        if fee and fee.get("possible_duplicate"):
            value += "（疑似重复收费，待核对）"
        return value

    def visa_fee_lines(row):
        covered = row.get("student_visa_package_included")
        student = row.get("student_visa_fee")
        guardian = row.get("guardian_visa_fee")
        other = row.get("other_visa_fee")
        if not any((covered, student, guardian, other)):
            return [fee_with_warning(row.get("visa_service_fee"))]
        lines = []
        if covered:
            lines.append("首次学生签证已包含在 A$2,400 服务套餐中")
        if student:
            lines.append(f"学生签证收费记录 · {fee_with_warning(student)}")
        if guardian:
            lines.append(f"陪读签证 · {fee_with_warning(guardian)}")
        elif covered:
            lines.append("陪读签证尚无收费记录")
        if other:
            lines.append(f"其他签证费用 · {fee_with_warning(other)}")
        return lines

    def commission_text(summary):
        if not summary:
            return "尚未建立学校佣金"
        label = summary["label"]
        received = summary.get("received_cents", 0)
        outstanding = summary.get("outstanding_cents", 0)
        if received and label == "已到账":
            return f"已到账 {aud(received)}"
        parts = [label]
        if received:
            parts.append(f"已到账 {aud(received)}")
        if outstanding:
            parts.append(f"还差 {aud(outstanding)}")
        return " · ".join(parts)

    financial_columns = (
        ("客户服务费", "client_service_fee", fee_with_warning),
        ("签证服务费", "visa_service_fee", None),
        ("学校佣金", "school_commission", commission_text),
    )

    def financial_line(line):
        tone = "neutral"
        if line.startswith(("已收清", "已到账")):
            tone = "success"
        if "待核对" in line or "等核对" in line or "还差" in line or "等学校付款" in line:
            tone = "pending"
        return f'<span class="revenue-recent-status revenue-status-pill--{tone}">{escape(line)}</span>'

    def financial_values(row, *, card=False):
        values = []
        for label, key, formatter in financial_columns:
            lines = visa_fee_lines(row) if key == "visa_service_fee" else [formatter(row.get(key))]
            value = "<br>".join(financial_line(line) for line in lines)
            if card:
                values.append(f'<span class="revenue-mobile-case__states">{label}　{value}</span>')
            else:
                values.append(f'<td class="revenue-recent-finance">{value}</td>')
        return "".join(values)

    def other_fees(row):
        return ' · <small>另有收费项目，见档案</small>' if row.get("other_fee_count") else ""

    variant = " revenue-workspace--mobile" if mobile else ""
    recent_sort = recent_sort if recent_sort in _RECENT_CASE_SORTS else "unpaid"
    recent = _order_recent_revenue_cases(data.get("recent_cases") or [], recent_sort)
    cases_href = str(data.get("cases_href") or "/revenue/cases")
    home_href = revenue_home_url("mobile" if mobile else "desktop")
    sort_options = ""
    for key, label in _RECENT_CASE_SORTS.items():
        current = ' aria-current="true"' if key == recent_sort else ""
        sort_options += f'<a href="{home_href}?sort={key}#revenue-recent-students"{current}>{label}</a>'
    sort_control = (
        f'<details class="revenue-recent-sort"><summary>排序 · {_RECENT_CASE_SORTS[recent_sort]}</summary>'
        f'<nav aria-label="最近记录排序">{sort_options}</nav></details>'
    )
    metrics = "".join(
        f'<a class="revenue-metric revenue-metric--{escape(str(item["key"]), quote=True)}" '
        f'href="{escape(str(item["href"]), quote=True)}">'
        f'<span class="revenue-metric-label">{escape(str(item["label"]))}</span>'
        f'<strong>{_money(int(item["value"])) if str(item["key"]).endswith("_cents") else int(item["value"])}</strong>'
        f'<small>查看明细</small></a>'
        for item in data.get("metrics") or []
        if item["key"] not in {"unmatched_statement_items", "open_exceptions"}
    )
    workspace_links = "".join(
        f'<a class="revenue-workspace-link" href="{escape(str(item["href"]), quote=True)}">'
        f'<strong>{escape(str(item["label"]))}</strong><span aria-hidden="true">→</span></a>'
        for item in data.get("workspace_links") or []
        if item.get("key") not in {"cases", "billing", "direct-commission", "reconciliation"}
    )
    desktop_rows = "".join(
        f'<tr><td><a class="revenue-row-link" href="{escape(str(row["href"]), quote=True)}">{escape(str(row["student_name"]))}</a></td>'
        f'<td>{escape(str(row["student_id"]))}</td><td>{escape(str(row["classification"]))}</td><td>{escape(str(row["business_type"]))}</td><td>{institution_text(row)}</td>'
        f'<td>{intake_text(row)}</td>{financial_values(row)}'
        f'<td>{escape(str(row["updated_at_display"]))}{other_fees(row)}</td></tr>'
        for row in recent
    ) or '<tr><td colspan="10" class="revenue-empty">暂无收费与佣金档案。</td></tr>'
    mobile_cases = "".join(
        f'<a class="revenue-mobile-case" href="{escape(str(row["href"]), quote=True)}">'
        f'<span class="revenue-mobile-case__top"><strong>{escape(str(row["student_name"]))}</strong></span>'
        f'<span>学生编号 {escape(str(row["student_id"]))}</span>'
        f'<span>{escape(str(row["business_type"]))} · {escape(str(row["classification"]))}</span>'
        f'<span>{institution_text(row)} · {intake_text(row)}</span>'
        f'{financial_values(row, card=True)}'
        f'<small>最后更新 {escape(str(row["updated_at_display"]))}</small>{other_fees(row)}</a>'
        for row in recent
    ) or '<p class="revenue-empty">暂无收费与佣金档案。</p>'
    financial_headers = "".join(f"<th>{label}</th>" for label, _, _ in financial_columns)
    recent_content = (
        f'<div class="revenue-mobile-cases">{mobile_cases}</div>'
        if mobile
        else f'<div class="revenue-table-scroll"><table><thead><tr><th>学生</th><th>学生编号</th><th>客户分类</th><th>业务类型</th><th>院校</th><th>入学期</th>{financial_headers}<th>最后更新</th></tr></thead><tbody>{desktop_rows}</tbody></table></div>'
    )
    access_badge = "仅限管理员" if data.get("can_administer", True) else "已授权用户"
    heading_links = []
    if not mobile:
        heading_links.extend(data.get("school_contract_links") or ())
        if not heading_links and (school_contract_href := data.get("school_contract_href")):
            heading_links.append(("学校佣金合同", school_contract_href))
    if kokos_href := data.get("kokos_href"):
        heading_links.insert(1, ("Master Agent 工作台", kokos_href))
    heading_buttons = "".join(
        f'<a class="revenue-secondary-link" href="{escape(href, quote=True)}">{escape(label)}</a>'
        for label, href in heading_links
    )
    template_href = data.get("commission_invoice_template_href")
    template_button = (
        f'<a class="revenue-secondary-link" href="{escape(template_href, quote=True)}">佣金发票模板</a>'
        if template_href and not mobile else ""
    )
    invoice_href = data.get("school_invoice_href")
    invoice_button = (
        f'<a class="revenue-primary-link" href="{escape(invoice_href, quote=True)}">开学校 Invoice</a>'
        if invoice_href and not mobile else ""
    )
    system_tools = (
        '<nav class="revenue-panel revenue-system-tools" aria-label="收入与佣金系统设置">'
        '<span class="revenue-eyebrow">系统设置</span>'
        '<a href="/revenue/initialization">收费规则与数据接入检查</a></nav>'
        if data.get("can_administer", True) else ""
    )
    return f"""
    <link rel="stylesheet" href="/assets/revenue.css">
    <main class="revenue-workspace revenue-home{variant}" data-revenue-schema="{escape(data['schema_version'])}">
      <header class="revenue-dashboard-heading">
        <div><span class="revenue-eyebrow">{access_badge}</span>
        <h1>收入与佣金</h1>
        <p>统一查看收费与佣金档案、客户收费、直接佣金、一级代理、合同与对账。</p></div>
        <div class="revenue-dashboard-actions">
          <a class="revenue-primary-link" href="{escape(cases_href, quote=True)}">查看收费与佣金档案</a>
          {invoice_button}{heading_buttons}{template_button}
        </div>
      </header>
      <section class="revenue-metrics" aria-label="收入与佣金摘要">{metrics}</section>
      <nav class="revenue-workspace-links" aria-label="收入与佣金工作区">{workspace_links}</nav>
      <article class="revenue-panel revenue-recent-panel" id="revenue-recent-students">
        <div class="revenue-panel-heading">
          <div><span class="revenue-eyebrow">实时数据</span><h2>最近有收费/佣金记录的学生</h2>
            <p>显示最近 10 条记录。</p></div>
          <div class="revenue-recent-controls">{sort_control}
            <a href="{escape(cases_href, quote=True)}">查看全部学生</a>
            <a href="/revenue/reconciliation">进入对账</a>
          </div>
        </div>{recent_content}
      </article>
      {system_tools}
      <input type="hidden" name="csrf" value="{escape(str(csrf), quote=True)}">
    </main>"""
