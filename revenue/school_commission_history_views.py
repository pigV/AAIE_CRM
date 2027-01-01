"""Forms and review history for off-system school commission evidence."""

from html import escape
from urllib.parse import urlencode

from revenue.school_commission_history import EVIDENCE_KINDS, KINDS, ROOT, STATES


def _esc(value):
    return escape(str(value or ""),quote=True)


def _aud(value):
    return "—" if value is None else f"AUD {value / 100:,.2f}"


def _input(name, label, *, kind="text", value="", required=False):
    return (f'<label>{label}<input name="{name}" type="{kind}" value="{_esc(value)}"'
            f'{" required" if required else ""}></label>')


def _choice(name, label, options, current=""):
    values = "".join(f'<option value="{_esc(key)}"{" selected" if key==current else ""}>'
                     f'{_esc(title)}</option>' for key,title in options.items())
    return f'<label>{label}<select name="{name}">{values}</select></label>'


def _link(row, label=None):
    return (f'<a href="/revenue/documents/{_esc(row["document_uid"])}/download">'
            f'{_esc(label or row["filename"])}</a>')


def _form(operation, security, fields, button, *, upload=False):
    enctype = ' enctype="multipart/form-data"' if upload else ""
    return (f'<form method="post" action="{ROOT}" class="revenue-action-form"{enctype}>'
            f'{security}<input type="hidden" name="operation" value="{operation}">'
            f'{fields}<button type="submit">{button}</button></form>')


def render_history(service, csrf, nonce, *, uid="", selected="", error="", can_edit=False):
    def security(part):
        return (f'<input type="hidden" name="csrf" value="{_esc(csrf)}">'
                f'<input type="hidden" name="idempotency_key" value="{_esc(nonce + ":" + part)}">'
                f'<input type="hidden" name="batch_uid" value="{_esc(uid)}">')
    notice = f'<p role="alert">{_esc(error)}</p>' if error else ""
    header = ('<section class="revenue-panel"><h2>历史学校佣金核对</h2>'
              '<p><a href="/revenue/contracts?tab=school">学校佣金合同与申领</a></p>'+notice)
    if not uid:
        rows = []
        for item in service.batches():
            href = ROOT+"?"+urlencode({"batch":item["uid"]})
            status = "待核对" if not service.reviews(item["uid"]) else "查看学生核对状态"
            rows.append(f'<li><a href="{_esc(href)}">{_esc(item["number"])} · {_esc(item["payer"])}</a>'
                        f' · {_esc(item["issued_on"])} · {_aud(item["gross_cents"])} · {status}</li>')
        register = ""
        if can_edit:
            fields = (_choice("kind","单据类型",KINDS)
                      +'<label>原件 PDF<input type="file" name="source" accept=".pdf" required></label>'
                      +'<p>维州 RCTI 直接从原件读取下列汇总字段。其他单据请逐项对照原件登记。</p>'
                      +_input("school_id","CRM 学校编号")
                      +_input("payer","付款主体")
                      +_input("number","单据编号")
                      +_input("issued_on","出具日",kind="date")
                      +_input("gross","含税合计（AUD；未申领核对凭证留空）")
                      +_input("settlement_period","单据结算期（如 2026 T3）"))
            register = '<h3>登记原件</h3>'+_form("batch",security("batch"),fields,"保存历史原件",upload=True)
        return header+('<ul>'+''.join(rows)+'</ul>' if rows else '<p>暂无历史凭证。</p>')+register+'</section>'

    batch = service.batch(uid)
    evidence = service.evidence(uid)
    reviews = service.reviews(uid)
    revisions = service.revisions(uid)
    allocated = sum(row["gross_cents"] for row in reviews)
    received = sum(row["received_cents"] for row in reviews)
    unallocated = batch["gross_cents"]-allocated
    summary = (f'<h3>{_esc(batch["number"])} · {_esc(KINDS[batch["kind"]])}</h3>'
               f'<p>{_esc(batch["payer"])} · {_esc(batch["issued_on"])}'
               f' · {_esc(batch.get("settlement_period"))} · {_link(batch)}</p>'
               f'<p>原件总额 {_aud(batch["gross_cents"])} · 待分配 {_aud(unallocated)} · 学生到账已匹配 {_aud(received)}</p>')
    if "net_cents" in batch:
        summary += f'<p>未税 {_aud(batch["net_cents"])} · GST {_aud(batch["gst_cents"])}</p>'
    missing = []
    if not reviews or unallocated or any(row["state"]=="pending" for row in reviews):
        missing.append("学生明细或分配待核对")
    if batch["gross_cents"] and received<batch["gross_cents"]:
        missing.append("公司银行入账或学生到账分配待核对")
    if missing:
        summary += '<p role="status">待核对：'+'、'.join(missing)+'。</p>'
    summary += f'<p><a href="{ROOT}">返回历史凭证</a></p>'

    def period_text(row):
        phase = f'第 {row["instalment_no"]} 期' if row["instalment_no"] else "全年／整期"
        return f'{_esc(row["student_id"])} · {_esc(row["school"])} · {_esc(row["course"])} · {row["commission_year"]} · {phase}'

    entries = []
    for row in reviews:
        status = STATES[row["state"]]
        if row["state"]=="claimed" and row["received_cents"]:
            status += " · 部分到账"
        href = ROOT+"?"+urlencode({"batch":uid,"review":row["uid"]})
        edit = f' · <a href="{_esc(href)}">核对或更正</a>' if can_edit else ""
        entries.append(f'<li>{period_text(row)} · {status} · {_aud(row["gross_cents"])}'
                       f' · 到账 {_aud(row["received_cents"])}{edit}<p>{_esc(row["note"])}</p></li>')
    table = '<h3>学生、年度与期次</h3>'+('<ul>'+''.join(entries)+'</ul>' if entries else '<p>尚无学生明细。</p>')
    support = '<h3>辅助凭证</h3><ul>'+''.join(
        f'<li>{_esc(EVIDENCE_KINDS[item["kind"]])} · {_esc(item["reference"])} · {_link(item)}'
        + (f' · {_esc(item["received_on"])} · {_aud(item["credit_cents"])}' if item["kind"]=="bank" else "")
        + '</li>' for item in evidence)+'</ul>'
    if reviews:
        table += '<details><summary>查看历次核对记录</summary><ul>'+''.join(
            f'<li>{period_text(row)} · {_esc(row["reviewed_at"])} · {STATES[row["state"]]}'
            f' · {_aud(row["gross_cents"])} · {_esc(row["note"])}</li>' for row in revisions
        )+'</ul></details>'
    if not can_edit:
        return header+summary+table+support+'</section>'

    current = next((r for r in reviews if r["uid"]==selected),{})
    fields = (_choice("kind","凭证类型",EVIDENCE_KINDS)
              +'<label>原件<input type="file" name="source" accept=".pdf,.csv,.png,.jpg,.jpeg" required></label>'
              +_input("reference","凭证编号或银行流水号",required=True)
              +_input("gross","银行单笔贷方金额（AUD）")
              +_input("received_on","银行入账日",kind="date")
              +'<label><input type="checkbox" name="incoming" value="1">银行凭证记录的是付给本公司的贷方入账</label>')
    support += _form("attach",security("attach"),fields,"登记辅助凭证",upload=True)
    fields = ('<input type="hidden" name="previous_revision" value="'+_esc(current.get("uid"))+'">'
              +_input("student_id","CRM 学生编号",value=current.get("student_id"),required=True)
              +_input("school_id","CRM 学校编号",value=current.get("school_id") or batch["school_id"],required=True)
              +_input("year","计佣年度",kind="number",value=current.get("commission_year"),required=True)
              +_input("phase","期次（全年／整期填 0）",kind="number",value=current.get("instalment_no") or "0",required=True)
              +_input("component_uid","课程记录编号（语言课须使用对应课程记录；主课可留空）",
                      value=current.get("component_uid") if not str(current.get("component_uid","")).startswith("history:") else "")
              +_choice("state","核对状态",STATES,current.get("state","pending"))
              +_input("gross","该期含税佣金（AUD）",value=f'{current["gross_cents"]/100:.2f}' if current.get("gross_cents") else ""))
    for name,label,kind in (("detail_uid","学生结算明细","detail"),("claim_uid","旧发票申领回执或校方确认","claim"),
                            ("bank_uid","本次要分配或更正的银行凭证","bank")):
        choices = {"":"请选择",**{item["uid"]:item["reference"] for item in evidence if item["kind"]==kind}}
        fields += _choice(name,label,choices,current.get(name,""))
    fields += (_input("bank_amount","本次凭证分配给该期的到账金额（AUD）")
               +_input("note","凭证核对或更正说明",value=current.get("note"),required=True)
               +'<label><input type="checkbox" name="reviewed" value="1" required>已核对原件及学生、学校、年度和期次</label>')
    table += '<h3>'+("更正所选期次" if current else "核对学生期次")+'</h3>'+_form(
        "review",security("review"),fields,"保存期次核对")
    return header+summary+table+support+'</section>'
