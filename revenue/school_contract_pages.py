"""Separate the confirmed school contracts from contract intake."""

import json
from html import escape
from urllib.parse import quote, urlencode

from revenue import vic_rcti
from revenue.institution_commission_draft import (
    CONFIRMED, FEE_PERIODS, GST_MODES, NSW_CLAIMS_ONLY, NSW_RATE_LABELS, NSW_REVIEW_SAVED, TIER_LABELS, InstitutionCommissionDraft,
)
from revenue.institution_commission_draft_views import ROOT as DRAFT_ROOT
from revenue.multischool_views import _render_active_contract_rules
from revenue.repository import RevenueRepository
from revenue.school_commission_pilot import FORMAL_CONTRACT
from revenue.school_contract_extract import TUITION_PERIODS
from revenue.school_contract_review import review_state
from revenue.school_invoice_release import REHEARSAL_RECIPIENT
from revenue.school_invoice_reminders import EMAIL
from revenue.state_school_commission import DISCARDED_CONTRACT_UPLOAD
from revenue.views import _aud_money, _hidden_security
from ui import ASSET_VERSION

CONFIRMED_ROOT = "/revenue/contracts"
UPLOAD_ROOT = CONFIRMED_ROOT + "/upload-school"
CONFIRMED_TITLE = "学校佣金合同与申领"
UPLOAD_TITLE = "新增／上传学校合同"
TARGET_FIELDS = {"school": "school_id", "provider": "higher_education_provider_id",
                 "authority": "education_authority"}
TARGET_LABELS = {"school": "中小学", "provider": "高等教育机构", "authority": "州／领地教育局"}


def confirmed_url(target):
    kind, key = target
    return CONFIRMED_ROOT + "?" + urlencode({TARGET_FIELDS[kind]: key})


def billing_url(target):
    return confirmed_url(target) + "&step=billing#school-invoice-mail-recipient"


def uploaded_contract_targets(connection, simulation):
    rows = connection.execute(
        """SELECT DISTINCT json_extract(s.canonical_json,'$.school_id'),
                           json_extract(s.canonical_json,'$.higher_education_provider_id'),
                           json_extract(s.canonical_json,'$.education_authority')
             FROM revenue_rule_snapshots s
             JOIN revenue_documents d ON d.uid=s.source_rule_uid
            WHERE s.rule_kind='commission' AND d.document_kind=?
              AND json_extract(s.canonical_json,'$.signed_confirmed')=1
              AND json_extract(s.canonical_json,'$.pilot_simulation')=?
              AND NOT EXISTS (SELECT 1 FROM revenue_audit_events removed
                               WHERE removed.action=? AND removed.aggregate_uid=s.uid)""",
        (FORMAL_CONTRACT, int(simulation), DISCARDED_CONTRACT_UPLOAD),
    )
    return {(kind, key) for row in rows for kind, key in zip(TARGET_FIELDS, row) if key is not None}


def reviewed_school_terms(connection, uid, profile):
    state = review_state(connection, uid)
    analysis, review = state["analysis"], state["review"]
    if not (analysis and review and analysis["run"] == review["run"]):
        return None
    fields = {key: field["value"] for key, field in review["fields"].items()}
    rates = {"本地档": "local_rate", "国际档": "international_rate"} if profile == "toorak" else {"统一比例": "rate"}
    required = ("school_name", "start", "end", "tuition_period", "conditions", *rates.values())
    if not all(fields.get(key) for key in required) or fields.get("gst") not in GST_MODES:
        return None
    conditions = " ".join(fields[key] for key in ("conditions", "local_scope", "international_scope",
                          "agency_application", "direct_exclusion", "invoice_condition") if fields.get(key))
    return (
        ("合同付款主体", fields["school_name"]),
        ("佣金比例", " · ".join(f"{label} {fields[key].rstrip('%')}%" for label, key in rates.items())),
        ("合同有效期", f'{fields["start"]} 至 {fields["end"]}'),
        ("计佣学费周期", TUITION_PERIODS[fields["tuition_period"]]),
        ("GST", GST_MODES[fields["gst"]]), ("申领条件", conditions),
        ("有效发票收件后付款期限", f'{fields["payment_days"]} 天' if fields.get("payment_days") else "未确认"),
    )


def _institution_fields(terms):
    policy = terms.get("rule_policy")
    from revenue.act_invoice import PAYMENT_TERMS_ZH, TARGET as ACT_TARGET

    rcti = terms.get("payment_mode") == vic_rcti.PAYMENT
    nsw = terms.get('payment_mode') == NSW_CLAIMS_ONLY
    labels = {**TIER_LABELS, **NSW_RATE_LABELS} if nsw else vic_rcti.LABELS if rcti else TIER_LABELS
    rates = " · ".join(f"{labels[key]} {basis_points / 100:g}%" for key, basis_points in terms["rates"].items())
    if policy:
        from revenue.commission_policy import PROOFS, STUDENT_TYPES

        rates = " · ".join(" / ".join(filter(None, (
            f'第 {band["year"]} 学年' if band["year"] else "", band["grade"], band["course"],
            STUDENT_TYPES.get(band["student_type"], ""),
            f'AUD {band["amount"] / 100:,.2f} 固定金额' if band["kind"] == "fixed" else f'{band["amount"] / 100:g}%',
        ))) for band in policy["bands"])
        extra = (("规则条款位置", policy["reference"]), ("实际开学后等待", f'{policy["wait_days"]} 天'))
        if policy["proof"]:
            extra += (("须核对的凭证", "、".join(PROOFS[key] for key in policy["proof"])),)
    else:
        extra = ()
    return (
        ("合同付款主体", terms["payer"]), ("佣金档位" if policy else "佣金比例", rates), *extra,
        ("合同有效期", f'{terms["start"]} 至 {terms["end"]}'),
        ("计佣学费周期", "普通课程首年，短于 12 个月按全程；IEC 另计，最多两学期、20 周"
         if nsw else FEE_PERIODS[terms["period"]]), ("GST", GST_MODES[terms["gst"]]),
        ("申领条件", terms["conditions"]),
        *((("开学后可申领", f'{terms["commencement_days"]} 天'),) if "commencement_days" in terms else ()),
        *((("学校注册凭证", "需要" if terms["registration_required"] else "无需"),) if "registration_required" in terms else ()),
        *((("合同所列收票邮箱", terms["invoice_email"]),) if terms.get("invoice_email") else ()),
        *((("结算方式", "按季度自动付款 · 教育局出具 RCTI"),) if rcti else
          (("付款期限", PAYMENT_TERMS_ZH),) if terms["target"] == list(ACT_TARGET) else (
            ("发票日期起付款期限" if terms.get("payment_trigger")=="invoice_date" else "有效发票收件后付款期限",
             f'{terms["payment_days"]} 天' if terms["payment_days"] is not None else "未约定"),
        )),
    )


def confirmed_contracts(connection, scope, actor, *, active_schools=None):
    schools = {}
    for key, school in (active_schools or {}).items():
        reviewed = []
        for uid, document, profile in school.get("drafts", ()):
            if profile and (terms := reviewed_school_terms(connection, uid, profile)):
                reviewed.append((document, terms, None))
        if school["active_contract_rules"] or reviewed:
            schools[("school", key)] = {
                "name": school["school_name"], "active": school["active_contract_rules"], "confirmed": reviewed,
                "periods": [(row[2], row[3]) for row in school["active_contract_rules"]],
            }
    confirmed = connection.execute(
        """SELECT a.aggregate_uid,a.after_json FROM revenue_audit_events a
            WHERE a.action=? AND a.aggregate_type='institution_commission_terms'
              AND a.id=(SELECT max(b.id) FROM revenue_audit_events b
                        WHERE b.action=a.action AND b.aggregate_uid=a.aggregate_uid)
            ORDER BY a.id DESC""",
        (CONFIRMED,),
    ).fetchall()
    from revenue.institution_contract_versions import payer_review_current

    repository = RevenueRepository(connection)
    confirmed.sort(key=lambda row: json.loads(row[1])["start"], reverse=True)

    for uid, payload in confirmed:
        try:
            workflow = InstitutionCommissionDraft(repository, scope, uid, actor)
        except (LookupError, PermissionError):
            continue
        school = schools.setdefault(workflow.target, {"name": workflow.name, "active": [], "confirmed": []})
        terms = json.loads(payload)
        school["confirmed"].append((workflow.document["uid"], _institution_fields(terms), uid))
        if not workflow.payer_review_required or payer_review_current(workflow, terms):
            school.setdefault("periods", []).append((terms["start"], terms["end"]))
        if terms.get("payment_mode") == NSW_CLAIMS_ONLY:
            school.setdefault("nsw_claims", set()).add(uid)
    return schools


def render_contract_expiry_notices(rows):
    if not rows:
        return ""
    entries = []
    for row in rows:
        status = "已过期，待续约" if row["days"] < 0 else "今天到期" if row["days"] == 0 else f'还有 {row["days"]} 天到期'
        link = confirmed_url(row["target"])
        entries.append(f'<li><a href="{escape(link, quote=True)}">{escape(row["school"])}</a>'
                       f' · {escape(row["expires"])} · {escape(status)}</li>')
    return f'<section class="panel"><h2>佣金合同到期（{len(entries)}）</h2><ul>{"".join(entries)}</ul></section>'


def render_fee_source_notices(rows):
    if not rows:
        return ""
    entries = []
    for row in rows:
        status = {
            "missing_source": "尚无已核实的官网学费来源",
            "pending_publication": "官网暂未公布或需要核对",
        }.get(row["status"], "官网获取未成功")
        entries.append(f'<li>{escape(row["school"])} · {row["year"]} 年 · {status}，请核对手动录入学费</li>')
    return f'<section class="panel"><h2>学校佣金学费待核对</h2><ul>{"".join(entries)}</ul></section>'


def render_claim_notices(rows):
    if not rows:
        return ""
    entries = []
    for row in rows:
        link = confirmed_url(row["target"]) + "&students=claimable"
        entries.append(f'<li><a href="{escape(link, quote=True)}">{escape(row["school"])}</a>'
                       f' · {row["students"]} 名学生可申领，请审核并开票</li>')
    return f'<section class="panel"><h2>学校佣金待申领</h2><ul>{"".join(entries)}</ul></section>'


def reviewed_nsw_contracts(connection, scope, actor):
    """Find saved NSW reviews for display without treating them as confirmed terms."""
    if "NSW" not in scope.education_authorities:
        return []
    rows = connection.execute(
        """SELECT aggregate_uid FROM revenue_audit_events
           WHERE action=? AND aggregate_type='nsw_commission_review'
           GROUP BY aggregate_uid ORDER BY max(id) DESC""",
        (NSW_REVIEW_SAVED,),
    ).fetchall()
    repository = RevenueRepository(connection)
    reviewed = []
    for (uid,) in rows:
        try:
            workflow = InstitutionCommissionDraft(repository, scope, uid, actor)
        except (LookupError, PermissionError):
            continue
        if workflow.nsw_review() and not workflow.terms():
            reviewed.append((workflow.name, uid))
    return reviewed


def _page(title, body, *, back_href="/revenue", back_label="返回收入与佣金"):
    return f'''<link rel="stylesheet" href="/assets/revenue.css?v={ASSET_VERSION}">
      <main class="revenue-workspace revenue-school-contract-page">
        <header class="revenue-dashboard-heading"><h1>{escape(title)}</h1>
          <a class="revenue-back-link" href="{escape(back_href, quote=True)}">{escape(back_label)}</a></header>
        {body}
      </main>'''


def render_school_template_selection(action, settings, csrf, token):
    versions = settings["versions"]
    names = {row["uid"]: row["name"] or ("版本 " + row["uid"][-8:]) for row in versions}
    default_name = names.get(settings["active_uid"], "尚无已发布版本")
    if not versions:
        return f'<p>发票模板版本：{escape(default_name)}</p>'
    selected = settings["selected_uid"]
    options = [f'<option value="">跟随当前已发布版本 · {escape(default_name)}</option>']
    for row in versions:
        uid = row["uid"]
        status = ("当前已发布" if uid == settings["active_uid"] else
                  "曾发布" if uid in settings["published"] else "草稿")
        options.append(f'<option value="{escape(uid, quote=True)}"{" selected" if uid == selected else ""}>'
                       f'{escape(names[uid])} · {status}</option>')
    current = names.get(settings["effective_uid"], default_name)
    return f'''<form method="post" action="{escape(action, quote=True)}" class="revenue-action-form">
        {_hidden_security(csrf, token, "school-template-selection")}
        <input type="hidden" name="billing_operation" value="template-selection">
        <input type="hidden" name="template_revision" value="{escape(settings["revision"], quote=True)}">
        <label>发票模板版本<select name="template_uid">{"".join(options)}</select></label>
        <p>本校当前使用：{escape(current)}</p>
        <button type="submit">保存本校模板</button>
      </form>'''


def render_payer_billing_details(action, fields, settings, csrf, token, *, simulation, allow_auto_mail=True,
                                 preview_href="", error="", template_form="", preview_label="预览 Invoice 1762 样张"):
    checked = " checked" if settings["enabled"] else ""
    verification_checked = " checked" if settings["verified"] else ""
    verified = "已核对" if settings["verified"] else "未核对"
    mode = "模拟投递" if simulation else "发送"
    def hidden_input(name, value):
        return f'<input type="hidden" name="{escape(name, quote=True)}" value="{escape(str(value), quote=True)}">'
    hidden = "".join(hidden_input(name, value) for name, value in fields.items())

    auto_mail_control = (
        f'<label><input name="enabled" type="checkbox" value="1"{checked}>签发后自动{mode}</label>'
        if allow_auto_mail else ""
    )
    from revenue.invoice_billing_details import ADDRESS_FIELDS

    parts = settings.get("address_parts")
    address = settings["address"]
    address_fields = "".join(
        f'<label>{label}<input name="{field}" maxlength="{limit}"'
        f'{" required" if field == "address_line_1" else ""} '
        f'value="{escape((parts or {}).get(field, ""), quote=True)}"></label>'
        for field, label, limit in ADDRESS_FIELDS
    )
    if address and not parts:
        address_fields = (
            f'<label>现有账单地址<textarea name="billing_address" maxlength="300" rows="3">'
            f'{escape(address)}</textarea></label>'
            f'<label><input type="checkbox" data-use-address-parts>改用分栏地址</label>'
            f'<fieldset data-address-parts hidden disabled><legend>账单地址</legend>{address_fields}</fieldset>'
        )
    else:
        address_fields = f'<fieldset><legend>账单地址</legend>{address_fields}</fieldset>'
    copy_fields = "".join(
        f'<label>{field.title()}（选填，逗号分隔）<input name="{field}" inputmode="email" maxlength="2048" '
        f'data-payer-email-pattern="{escape(EMAIL.pattern, quote=True)}" '
        f'data-payer-test-recipient="{escape(REHEARSAL_RECIPIENT.casefold(), quote=True)}" '
        f'aria-describedby="payer-{field}-error" value="{escape(settings.get(field, ""), quote=True)}">'
        f'<span id="payer-{field}-error" class="notice error" aria-live="polite" hidden></span></label>'
        for field in ("cc", "bcc")
    )
    contract_address = settings.get("contract_recipient", "")
    recipient = settings["recipient"] or contract_address
    contract_note = (f'<p>合同所列收票邮箱：{escape(contract_address)}。请核对后保存实际收票地址。</p>'
                     if contract_address else "")
    form = f'''
      <form method="post" action="{escape(action, quote=True)}" class="revenue-action-form">
        {_hidden_security(csrf, token, "payer-billing-details")}{hidden}
        {hidden_input("settings_revision", settings["settings_revision"])}
        {hidden_input("billing_revision", settings["revision"])}
        <label>发票显示名称<input name="billing_name" maxlength="180" required
               value="{escape(settings['name'], quote=True)}"></label>
        {address_fields}
        <label>联系电话（选填）<input name="billing_phone" type="tel" maxlength="60"
               value="{escape(settings['phone'], quote=True)}"></label>
        {contract_note}
        <label>收票邮箱（多个地址用逗号分隔）<input name="recipient" type="text" inputmode="email"
               spellcheck="false" maxlength="2048" required aria-describedby="payer-email-error"
               data-payer-email-pattern="{escape(EMAIL.pattern, quote=True)}"
               data-payer-test-recipient="{escape(REHEARSAL_RECIPIENT.casefold(), quote=True)}"
               value="{escape(recipient, quote=True)}">
          <span id="payer-email-error" class="notice error" aria-live="polite" hidden></span>
        </label>
        {copy_fields}
        <label><input name="verified" type="checkbox" value="1"{verification_checked}>我已核对收票邮箱及抄送地址</label>
        {auto_mail_control}
        <button type="submit">保存开票资料</button>
      </form>'''

    summary = ""
    if settings["revision"]:
        values = (
            ("发票显示名称", escape(settings["name"])),
            ("账单地址", "<br>".join(map(escape, settings["address"].splitlines()))),
            ("联系电话", escape(settings["phone"])),
            ("收票邮箱", "<br>".join(escape(address.strip()) for address in settings["recipient"].split(","))),
            ("Cc", escape(settings.get("cc", ""))),
            ("Bcc", escape(settings.get("bcc", ""))),
        )
        rows = "".join(f"<div><dt>{label}</dt><dd>{value or '未填写'}</dd></div>" for label, value in values)
        summary = f'''<div class="revenue-school-contract-summary revenue-school-billing-summary">
          <h4>当前已保存的开票资料</h4><dl>{rows}</dl></div>'''
        form = f'''<details class="revenue-school-billing-editor"{' open' if error else ''}>
          <summary>修改</summary>
          {form}
        </details>'''
    preview = (f'<p><a class="button-link secondary" href="{escape(preview_href, quote=True)}" '
               f'target="_blank" rel="noopener">{escape(preview_label)}</a></p>' if preview_href else "")
    feedback = f'<p role="alert">{escape(error)}</p>' if error else ""
    return f'''<section id="school-invoice-mail-recipient">
      <h3>学校开票资料</h3><p>以下资料会显示在发票 Invoice To 区块。{verified} · 发信抄送 accounts@aaie.com.hk</p>
      {feedback}{template_form}{summary}{preview}
      {form}
      <script src="/assets/school-invoice-billing.js" defer></script>
      </section>'''


def render_authority_finance(state, terms, payer, csrf, token):
    if payer:
        href = "/revenue/commission-invoice-templates?" + urlencode({"education_authority": state})
        return (f'<section><h3>正式发票配置</h3><p>付款主体 {escape(payer["legal_name"])}</p>'
                f'<a class="secondary button-link" href="{escape(href, quote=True)}">'
                '正式模板与财务资料</a></section>')
    action = DRAFT_ROOT + "/" + quote(terms["uid"], safe="")
    return f'''<section><h3>正式发票配置</h3>
      <form method="post" action="{escape(action, quote=True)}" class="revenue-action-form">
        {_hidden_security(csrf, token, "authority-payer")}
        <input type="hidden" name="operation" value="authority-payer">
        <p>合同付款主体 {escape(terms["payer"])}</p>
        <label><input type="checkbox" name="reviewed" value="1" required>已核对法定付款主体</label>
        <button type="submit">登记教育局付款主体</button>
      </form></section>'''


def _billing_recipient_label(settings):
    if settings is None:
        return "暂无法读取"
    recipient = settings["recipient"]
    if not recipient:
        return "尚未填写"
    status = "已核对" if settings["verified"] else "待核对"
    return f"{recipient} · {status}"


def _contract_list_item(href, name, category, state, *, pending=False, summary=None, authority=""):
    tone = "pending" if pending else "success"
    accessible_label = f"{name} · {state} · {category}"
    statistics = _school_student_statistics(href, summary, extra=authority) if summary is not None else ""
    item_class = ' class="revenue-contract-item-with-statistics"' if statistics else ""
    return (
        f'<li{item_class}><a href="{escape(href, quote=True)}" aria-label="{escape(accessible_label, quote=True)}">'
        f'<span class="revenue-contract-item-name">{escape(name)}</span>'
        f'<span class="revenue-contract-item-category">{escape(category)}</span>'
        f'<span class="revenue-status-pill revenue-status-pill--{tone}">{escape(state)}</span>'
        f'</a>{statistics}</li>'
    )


def _history_link(href):
    return f'<a href="{escape(href + "&students=history", quote=True)}">历史注册学生</a>'


def render_k12_register(target, name, register, display_name, *, school_id=None, year="", start="", end="",
                        tuition_refresh=None):
    fields = {TARGET_FIELDS[target[0]]: target[1], "students": "history"}
    if school_id is not None:
        fields["authority_school_id"] = school_id
    hidden = "".join(f'<input type="hidden" name="{key}" value="{escape(str(value), quote=True)}">'
                     for key, value in fields.items())
    reset_href = CONFIRMED_ROOT + "?" + urlencode(fields)
    form = f"""
        <form method="get" action="{CONFIRMED_ROOT}">
          {hidden}
          <label>年度 <input type="number" name="year" min="1" max="9999" value="{escape(year, quote=True)}"></label>
          <label>开始日期 <input type="date" name="from" value="{escape(start, quote=True)}"></label>
          <label>结束日期 <input type="date" name="to" value="{escape(end, quote=True)}"></label>
          <button type="submit">查询</button>
          <a href="{escape(reset_href, quote=True)}">查看全部</a>
        </form>"""

    tuition_form = ""
    if tuition_refresh:
        selected_school, csrf, result = tuition_refresh
        status = (result or {}).get("status")
        messages = {
            "pending": "已提交更新，等待学费任务处理。",
            "updated": "已更新 {count} 条官网学费。",
            "unchanged": "已核对官网，现有学费没有变化。",
            "pending_publication": "官网未提供可核实的该年度学费，保留现有学费。",
            "fetch_failed": "暂时无法读取官网，保留现有学费。可以稍后重试。",
            "missing_source": "该学校、学年暂无可用的官网学费来源，保留现有学费。",
            "forbidden": "更新请求的授权已失效，请核对佣金提醒账号设置。",
        }
        message = messages.get(status, "").format(count=(result or {}).get("changed_count", 0))
        refresh_href = reset_href + "&" + urlencode({"year": year})
        if status == "pending":
            tuition_form = f'<p role="status">{escape(message)} <a href="{escape(refresh_href, quote=True)}">查看更新结果</a></p>'
        else:
            note = f'<p role="status">{escape(message)}</p>' if message else ""
            tuition_form = f"""{note}<form method="post" action="/revenue/contracts/refresh-tuition">
              <input type="hidden" name="csrf" value="{escape(str(csrf), quote=True)}">
              <input type="hidden" name="school_id" value="{selected_school}">
              <input type="hidden" name="year" value="{escape(year, quote=True)}">
              <button type="submit">更新官网学费</button>
            </form>"""

    def student_link(sid):
        href = "/revenue/cases?" + urlencode({"q": sid})
        return f'<a href="{escape(href, quote=True)}">{escape(display_name(sid))}</a> <span>{escape(sid)}</span>'

    students, pending = [], []
    for sid, periods in register["registered"].items():
        details = []
        for period in periods:
            status = "在读" if period["status"] == "active" else "已结束在读"
            dates = f'{period["start"] or "开始日期待核对"} 至 {period["end"] or ("今" if period["status"] == "active" else "结束日期待核对")}'
            grade = period["year_level"] or "年级待核对"
            fee_label = ""
            if fee := period.get("tuition"):
                fee_label = {
                    "grade_required": "该年度年级待确认", "missing": "该年度学费待补充",
                    "conflict": "该年度学费有冲突，待核对",
                }.get(fee["status"], "")
                if fee["status"] == "resolved":
                    source = "官网" if fee["source_type"] == "official_school_website" else "系统录入"
                    fee_label = f'{_aud_money(fee["cents"])} 年学费（{source}）'
                fee_label = f" · {escape(fee_label)}"
            details.append(f'<li>{escape(status)} · {escape(dates)} · 入读年级 {escape(grade)}{fee_label}</li>')
        students.append(f'<li>{student_link(sid)}<ul>{"".join(details)}</ul></li>')
    for sid, records in register["unregistered"].items():
        details = "、".join(" ".join(filter(None, (row["source"], row["date"]))) for row in records)
        pending.append(f'<li>{student_link(sid)} · {escape(details)}</li>')

    undated = register["undated"]
    note = f"<p>{undated} 名学生有入读日期待核对。按日期筛选时仅统计日期明确的记录。</p>" if undated else ""
    back = _authority_register_href(target[1]) if school_id is not None else confirmed_url(target)
    body = (
        f'<section class="revenue-panel"><h2>{escape(name)}</h2>{form}{tuition_form}'
        f'<h3>注册学生 {len(students)} 人</h3>{note}'
        f'<ul class="revenue-school-student-results">{"".join(students)}</ul>'
        f'<h3>申请或 Offer 未确认注册 {len(pending)} 人</h3>'
        f'<ul class="revenue-school-student-results">{"".join(pending)}</ul></section>'
    )
    return _page("历史注册学生", body, back_href=back, back_label=f"返回{CONFIRMED_TITLE}")


def _school_student_count_links(href, summary):
    count = summary["claimable"]
    claimable = (
        f'<a href="{escape(href + "&students=claimable", quote=True)}">'
        f'可申领学生 <strong>{count}</strong> 人</a>'
        if count is not None else f'<span>可申领 · {escape(summary["status"])}</span>'
    )
    total = (f'<a href="{escape(href + "&students=all", quote=True)}">'
             f'总学生 <strong>{summary["students"]}</strong> 人</a>')
    return total, claimable


def _school_student_statistics(href, summary, *, extra=""):
    total, claimable = _school_student_count_links(href, summary)
    return f'<div class="revenue-school-student-statistics">{total}{claimable}{extra}</div>'


def _authority_register_href(state, *, include_empty=False):
    query = {"expand_authority": state}
    if include_empty:
        query["include_empty"] = 1
    return CONFIRMED_ROOT + "?" + urlencode(query) + "#authority-" + state


def _authority_school_href(target, school_id, *, include_empty=False):
    query = {"authority_school_id": school_id}
    if include_empty:
        query["include_empty"] = 1
    return confirmed_url(target) + "&" + urlencode(query)


# Keep the layout that protects count links with the markup so a cached or missing
# Revenue stylesheet cannot apply the generic 720px table minimum on a phone.
_AUTHORITY_SCHOOL_LAYOUT = """<style>
.revenue-panel .revenue-authority-school-table { min-width: 0; }
@media (max-width: 700px) {
  .revenue-authority-school-table,
  .revenue-authority-school-table tbody { display: block; }
  .revenue-authority-school-table thead {
    clip-path: inset(50%);
    height: 1px;
    overflow: hidden;
    position: absolute;
    width: 1px;
  }
  .revenue-authority-school-table tbody tr {
    border: 1px solid var(--revenue-line);
    border-radius: 10px;
    display: flex;
    flex-wrap: wrap;
    gap: 8px;
    margin: 0 0 8px;
    padding: 10px 12px;
  }
  .revenue-authority-school-table tbody :is(th, td) { border: 0; padding: 0; }
  .revenue-authority-school-table tbody th { flex-basis: 100%; white-space: normal; overflow-wrap: anywhere; }
  .revenue-authority-school-table tbody td { width: auto; }
}
</style>"""


def _authority_school_breakdown(target, state_name, rows, *, include_empty):
    state = target[1]
    toggle = _authority_register_href(state, include_empty=not include_empty)
    toggle_label = "隐藏零人学校" if include_empty else "显示零人学校"
    items = []
    for school in rows:
        href = _authority_school_href(target, school["id"], include_empty=include_empty)
        total, claimable = _school_student_count_links(href, school)
        items.append(
            f'<tr role="row"><th scope="row" role="rowheader">{escape(school["name"])}</th>'
            f'<td role="cell"><div class="revenue-school-student-statistics">{total}{_history_link(href)}</div></td>'
            f'<td role="cell"><div class="revenue-school-student-statistics">{claimable}</div></td></tr>'
        )
    listing = (
        '<table class="revenue-authority-school-table" role="table" aria-label="按学校统计">'
        '<thead role="rowgroup"><tr role="row"><th scope="col" role="columnheader">学校</th>'
        '<th scope="col" role="columnheader">总学生</th><th scope="col" role="columnheader">可申领学生</th>'
        '</tr></thead><tbody role="rowgroup">' + "".join(items) + '</tbody></table>'
        if items else '<p class="revenue-empty">暂没有学校有符合统计条件的学生。</p>'
    )
    return (
        _AUTHORITY_SCHOOL_LAYOUT
        + f'<section class="revenue-authority-breakdown" id="authority-{escape(state, quote=True)}" '
        f'aria-label="{escape(state_name, quote=True)}学校汇总">'
        f'<div class="revenue-authority-breakdown-heading"><h3>学校汇总</h3>'
        f'<a href="{escape(toggle, quote=True)}">{toggle_label}</a></div>{listing}</section>'
    )


def render_school_commission_students(target, name, summary, view, *, authority_school_id=None, include_empty=False):
    title = "可申领学生" if view == "claimable" else "总学生"
    href = confirmed_url(target)
    back = CONFIRMED_ROOT
    school_heading = ""
    if authority_school_id is not None:
        href = _authority_school_href(target, authority_school_id, include_empty=include_empty)
        back = _authority_register_href(target[1], include_empty=include_empty)
        school_heading = f'<p class="revenue-authority-context">{escape(name)}</p>'
        name = summary["school_name"]
    cards = []
    for row in summary["rows"]:
        projects = "".join(
            f'<li>{escape(project.get("school_name") or project.get("course") or "")}'
            f' {escape(FEE_PERIODS.get(period, period or "入学项目"))} · {_aud_money(project["gross_cents"])}</li>'
            for project in row["projects"] for period in (project.get("academic_period"),)
        )
        if projects:
            details = f'<strong>可申领 · {len(row["projects"])} 个项目</strong><ul>{projects}</ul>'
        else:
            reason = summary["status"] or "；".join(row["reasons"]) or "暂无可申领项目"
            details = f'<span>{escape(reason)}</span>'
        cards.append(
            f'<li><a href="{escape(row["href"], quote=True)}">{escape(row["name"])}</a>'
            f' <span>{escape(row["id"])}</span>'
            f'<dl><div><dt>学校关联</dt><dd>{escape(row["sources"])}</dd></div>'
            f'<div><dt>入学期</dt><dd>{escape(row["intake"] or "—")}</dd></div></dl>'
            f'{details}</li>'
        )
    results = (
        f'<ul class="revenue-school-student-results" role="list">{"".join(cards)}</ul>' if cards else
        f'<p class="revenue-empty">{escape(summary["status"] if view == "claimable" and summary["status"] else "暂无符合条件的学生。")}</p>'
    )
    body = (
        f'<section class="revenue-panel" aria-label="{title}明细">{school_heading}<h2>{escape(name)}</h2>'
        f'{_school_student_statistics(href, summary)}{results}</section>'
    )
    return _page(title, body, back_href=back, back_label=f"返回{CONFIRMED_TITLE}")


def render_confirmed_contracts(schools, target=None, *, mail_form="", authority_finance="", claim_href="",
                               title=CONFIRMED_TITLE, reviewed_nsw=(), can_edit=False, billing_href="",
                               billing_settings=None, summaries=None, expanded_authority="", expanded_schools=(),
                               contract_history="", renewal_href="",
                               include_empty=False):
    if target is None:
        ordered = sorted(schools.items(), key=lambda pair: (pair[1]["name"].casefold(), pair[0]))
        entries = []
        for key, school in ordered:
            toggle = ""
            expanded = key == ("authority", expanded_authority)
            if key[0] == "authority":
                href = CONFIRMED_ROOT if expanded else _authority_register_href(key[1])
                label = "收起学校" if expanded else "展开学校"
                toggle = (
                    f'<a href="{escape(href, quote=True)}" aria-label="{label} · {escape(school["name"], quote=True)}">'
                    f'{label}</a>'
                )
            entries.append(_contract_list_item(
                confirmed_url(key), school["name"], TARGET_LABELS[key[0]], "已确认",
                summary=(summaries or {}).get(key), authority=toggle,
            ))
            if expanded:
                entries.append('<li class="revenue-authority-breakdown-item">'
                               + _authority_school_breakdown(key, school["name"], expanded_schools,
                                                            include_empty=include_empty) + '</li>')
        entries.extend(
            _contract_list_item(
                f"{DRAFT_ROOT}/{quote(uid, safe='')}?contract_only=1",
                name, TARGET_LABELS["authority"], "已核对，待启用", pending=True,
            )
            for name, uid in reviewed_nsw
        )
        listing = (
            f'<ul class="revenue-contract-list" role="list" data-school-contract-list>{"".join(entries)}</ul>'
            if entries else '<p class="revenue-empty">暂无已确认的学校佣金合同。</p>'
        )
        history_link = '<p><a href="/revenue/school-commission-history">历史学校佣金核对</a></p>' if can_edit else ""
        return _page(CONFIRMED_TITLE, f'<section class="revenue-panel">{history_link}{listing}</section>')

    school = schools[target]
    billing_recipient = _billing_recipient_label(billing_settings)
    content = f'<h2>{escape(school["name"])}</h2><div class="revenue-school-contract-actions">'
    if billing_href:
        label = "返回学校佣金" if mail_form else "学校开票资料"
        content += f'<p><a class="button-link secondary" href="{escape(billing_href, quote=True)}">{label}</a></p>'
    if target[0] == "school":
        content += f"<p>{_history_link(confirmed_url(target))}</p>"
    if claim_href:
        content += f'<p><a class="button-link primary" href="{escape(claim_href, quote=True)}">选学生并生成发票草稿</a></p>'
    content += "</div>"
    if school["active"]:
        edit_links = {uid: confirmed_url(target) + "&edit_commission=" + quote(uid, safe="")
                      for uid, *_ in school["active"]} if can_edit else {}
        content += _render_active_contract_rules(school["active"], include_claim_terms=True, edit_links=edit_links,
                                                 billing_recipient=billing_recipient)
    for uid, fields, workflow_uid in school["confirmed"]:
        label = ("查看 NSW 学生与预计佣金" if workflow_uid in school.get("nsw_claims", ())
                 else "查看可申领学生和发票草稿")
        workflow_link = (
            f'<p><a href="{DRAFT_ROOT}/{quote(workflow_uid, safe="")}">{label}</a></p>'
            if workflow_uid else ""
        )
        edit_url = confirmed_url(target) + "&edit_commission=" + quote(workflow_uid, safe="") if can_edit and workflow_uid else ""
        edit_link = f'<a class="button-link secondary" href="{escape(edit_url, quote=True)}">编辑佣金条款</a>' if edit_url else ""
        rows = "".join(f'<div><dt>{label}</dt><dd>{escape(value)}</dd></div>'
                       for label, value in (*fields, ("学校收票邮箱", billing_recipient)))
        content += f'''<article class="revenue-school-contract-summary">
          <h3>已确认条款</h3><dl>{rows}</dl>
          <a href="/revenue/documents/{quote(uid, safe="")}/view">查看原合同 PDF</a> {edit_link}{workflow_link}</article>'''
    if renewal_href and can_edit:
        content += f'<p><a href="{escape(renewal_href, quote=True)}">上传续约合同</a></p>'
    content += contract_history
    body = f'<section class="revenue-panel">{content}{authority_finance}{mail_form}</section>'
    return _page(title, body, back_href=CONFIRMED_ROOT, back_label=f"返回{CONFIRMED_TITLE}")


def render_contract_upload(schools, providers, csrf, token, *, authorities=(), renewal=False, renewal_of="", pending=()):
    groups = []
    renewal_input = (f'<input type="hidden" name="renewal" value="1">'
                     f'<input type="hidden" name="renewal_of" value="{escape(renewal_of, quote=True)}">'
                     if renewal else "")
    for kind, institutions in (("school", schools), ("provider", providers), ("authority", authorities)):
        options = "".join(
            f'<option value="{kind}:{key}">{escape(name)}</option>'
            for key, name in sorted(institutions, key=lambda item: (item[1].casefold(), item[0]))
        )
        if options:
            groups.append(f'<optgroup label="{TARGET_LABELS[kind]}">{options}</optgroup>')
    form = f'''<form method="post" action="{CONFIRMED_ROOT}/school/configurable-draft"
                  enctype="multipart/form-data" class="revenue-action-form" data-school-contract-intake>
          {_hidden_security(csrf, token, "school-contract-intake")}{renewal_input}
          <label>搜索学校或教育局<input type="search" data-school-search placeholder="输入校名或州别关键词"></label>
          <label>从学校资料库选择学校或教育局<select name="institution" required>
            <option value="">请选择学校</option>{"".join(groups)}</select></label>
          <p data-school-no-results class="revenue-action-form__wide" role="status" hidden>没有符合条件的学校。</p>
          <fieldset class="revenue-action-form__wide" data-contract-upload-fields hidden disabled>
            <legend>上传签署合同</legend>
            <label class="global-file-drop-zone" data-file-drop-zone data-school-contract-drop>
              拖入签署合同 PDF，或点击选择
              <input name="contract_file" type="file" accept=".pdf,application/pdf" required>
              <small data-file-drop-summary role="status"></small>
            </label>
            <button class="primary" type="submit">上传并分析合同</button>
          </fieldset>
        </form><script src="/assets/school-contract-intake.js" defer></script>''' if groups else "<p>CRM 资料库中暂无尚未上传佣金合同的可选学校。</p>"
    body = f'<section class="revenue-panel revenue-contract-upload">{form}</section>'
    if pending:
        pending_links = "".join(
            _contract_list_item(
                f"{DRAFT_ROOT}/{quote(uid, safe='')}?contract_only=1",
                label, "继续核对合同", "待核对", pending=True,
            )
            for label, uid in pending
        )
        body += (
            '<section class="revenue-panel revenue-contract-pending"><h2>已上传，待核对</h2>'
            f'<ul class="revenue-contract-list" role="list" data-pending-contracts>{pending_links}</ul></section>'
        )
    return _page("上传续约合同" if renewal else UPLOAD_TITLE, body)


def render_contract_history(connection, target, simulation, *, can_review):
    from revenue.institution_contract_versions import payer_review, payer_snapshot, period, today, versions

    entries = versions(connection, target, simulation)
    cards = []
    by_document = {item["document_uid"]: index for index, item in enumerate(entries, 1)}
    day = today()
    for index, item in reversed(list(enumerate(entries, 1))):
        start, end = period(item)
        verified = item["terms"]
        status = ("待核对条款" if not start else "尚未生效" if start > day
                  else "已到期" if end and end < day else "有效期内")
        kind = f'续约自 V{by_document[item["renewal_of"]]}' if item["renewal_of"] in by_document else "签署版本"
        review = payer_review(connection, item["uid"], verified["revision"]) if verified else None
        billing_current = payer_snapshot(connection, target, verified, simulation) if verified else None
        current = bool(review and review["payer"] == billing_current)
        if verified:
            if current:
                status += " · 付款主体已核对"
            elif item["review_required"] or not billing_current:
                status += " · 付款主体待核对"
            else:
                status += " · 已有开票资料，版本核对待记档"
        review_link = (f'<a href="{DRAFT_ROOT}/{quote(item["uid"], safe="")}?contract_only=1&amp;payer_review=1">'
                       '核对本版本付款主体</a>' if can_review and verified else "")
        archived = payer_review(connection, item["uid"])
        snapshot = ""
        if archived:
            billing = archived["payer"]
            summary = " · ".join(str(billing[k]) for k in ("legal_name","bill_to","address","recipient","abn")
                                 if billing.get(k))
            snapshot = f'<p>上次核对留档 {escape(summary)} · {escape(archived["reference"])}</p>'
        revisions = "".join(
            f'<li>{escape(r["reviewed_at"][:10])} · {escape(r["start"])} 至 {escape(r["end"])}'
            f' · {escape(r["payer"])} · {escape(GST_MODES.get(r.get("gst"), "GST 待核对"))}</li>'
            for r in reversed(item["revisions"])
        )
        audit = f'<details><summary>条款确认及纠正记录</summary><ul>{revisions}</ul></details>' if revisions else ""
        cards.append(
            f'<article class="revenue-school-contract-summary"><h3>合同 V{index} · {escape(kind)}</h3>'
            f'<p>{escape(status)} · {escape(start or "待确认")} 至 {escape(end or "待确认")}</p>'
            f'<a href="/revenue/documents/{quote(item["document_uid"], safe="")}/view">查看签署原件</a> '
            f'{review_link}{snapshot}{audit}</article>'
        )
    return '<section><h2>合同历史版本</h2>' + "".join(cards) + "</section>" if cards else ""


def pending_contracts(connection, scope, actor):
    """List every in-scope pending institution upload, including ordinary schools."""
    drafts = connection.execute(
        """SELECT s.uid FROM revenue_rule_snapshots s
           JOIN revenue_documents d ON d.uid=s.source_rule_uid
           WHERE s.rule_kind='commission' AND d.document_kind=?
             AND json_extract(s.canonical_json,'$.pilot_entity_id')=0
             AND json_extract(s.canonical_json,'$.pilot_simulation')=?
             AND NOT EXISTS (SELECT 1 FROM revenue_contract_versions v WHERE v.document_id=d.id)
             AND NOT EXISTS (SELECT 1 FROM revenue_audit_events a
                              WHERE a.aggregate_uid=s.uid AND a.action IN (?,?))
           ORDER BY s.id DESC""",
        (FORMAL_CONTRACT, int(scope.simulation), CONFIRMED, DISCARDED_CONTRACT_UPLOAD),
    ).fetchall()
    repository = RevenueRepository(connection)
    pending = []
    for (uid,) in drafts:
        try:
            workflow = InstitutionCommissionDraft(repository, scope, uid, actor)
        except (LookupError, PermissionError):
            continue
        pending.append((workflow.name, uid))
    return pending
