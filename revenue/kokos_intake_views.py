"""Owner-only forms for KOKOS evidence and preview matching."""

from datetime import date
from html import escape

from revenue.kokos_intake import ENTITY, ROOT, href
from revenue.kokos_course_reviews import CHANNELS, OFFICES
from revenue.master_agent_contracts import BASES, OFFICE_OPTIONS


def _e(value):
    return escape(str(value) if value is not None else "", quote=True)


def _money(value):
    return f"{value/100:,.2f}" if value is not None else "待核对"


def _link(url, text):
    return f'<a href="{_e(url)}">{_e(text)}</a>'


def _input(name, label, value="", *, kind="text", required=True, extra=""):
    return (f'<label>{label}<input name="{name}" type="{kind}" value="{_e(value)}"'
            f'{" required" if required else ""} {extra}></label>')


def render(data, csrf, token, line=0, error=""):
    agent = data.get("agent")
    agent_uid = agent["uid"] if agent else ""
    opened = data.get("open_section", "")

    def post(action, fields, button, *, upload=False, back_url="", **fixed):
        enctype=' enctype="multipart/form-data"' if upload else ""
        selected = data.get("selected")
        params = {"agent": agent_uid} if agent_uid else {}
        if action in {"agent-contract", "agent-activate"}:
            params["section"] = "upload" if action == "agent-contract" else "history"
        elif action == "agent-commission-evidence":
            params["section"] = "receivables"
        elif agent_uid == ENTITY:
            params["section"] = "more"
        if selected:
            params.update(preview=selected["uid"], line=line, student=data["student"])
        target = href(**params)
        subject = fixed.get("review_uid") or fixed.get("contract_uid")
        hidden="".join(f'<input type="hidden" name="{name}" value="{_e(value)}">' for name,value in {
            "csrf":csrf,"idempotency_key":token+":"+action+(":"+subject if subject else ""),"operation":action,**fixed,
        }.items())
        controls = f'<button type="submit">{button}</button>'
        if back_url:
            controls = (f'<div class="master-agent-form-actions">{controls}'
                        f'<a class="master-agent-return" href="{_e(back_url)}">返回详情</a></div>')
        return (f'<form method="post" action="{_e(target)}"{enctype} class="revenue-action-form">'
                +hidden+fields+controls+"</form>")

    result = ['<link rel="stylesheet" href="/assets/revenue.css">',
              '<section class="revenue-panel master-agent-overview">' if agent else '<section class="revenue-panel">']
    if error:
        result.append(f'<p role="alert">{_e(error)}</p>')
    if not agent:
        result.append('<p><a href="/revenue">返回收入与佣金</a></p><h2>代理目录</h2><ul>')
        result.extend(f'<li>{_link(href(agent=row["uid"]),row["legal_name"])}</li>' for row in data["agents"])
        result.append("</ul>")
        result.append(post("agent-register", _input("agent_name","Master Agent 名称",extra='maxlength="180"'),
                           "新增 Master Agent"))
        if "offer_claim" in data:
            result.append(_claim_lookup(data["offer_claim"], ""))
        return "".join([*result, "</section>"])

    result.append(f'<header class="master-agent-heading">'
                  f'<a class="master-agent-return" href="{_e(ROOT)}">返回代理目录</a>'
                  f'<h2>{_e(agent["legal_name"])}</h2></header>')
    contracts = data["agent_contracts"]
    result.append(_agent_summary(contracts, data["agent_students"], bool(data.get("contracts"))))
    result.append('<div class="master-agent-actions">')
    result.append(_agent_upload(agent, post, opened == "upload"))
    result.append(_agent_students(data["agent_students"], opened == "students"))
    result.append('</div><div class="master-agent-secondary">')
    result.append(_agent_history(agent, contracts, post, opened == "history"))
    show_more = opened in {"more", "receivables"} or bool(data.get("selected")) or "offer_claim" in data
    result.append(f'<details class="master-agent-disclosure" id="master-agent-more"{" open" if show_more else ""}>'
                  '<summary>更多操作<span aria-hidden="true" class="master-agent-toggle"></span></summary>'
                  '<div class="master-agent-disclosure-body">')
    claim = data.get("offer_claim")
    result.append(f'<details id="master-agent-claim"{" open" if claim else ""}>'
                  '<summary>按 Offer 核对申领依据</summary>'
                  + _claim_lookup(claim, agent_uid) + '</details>')
    result.append(_agent_receivables(data.get("agent_receivables", {}), data["agent_students"],
                                    post, opened == "receivables"))
    if agent_uid != ENTITY:
        return "".join([*result, "</div></details></div></section>"])

    result.append('<h2>KOKOS 专区</h2>'
                  f'<p>{_link("#kokos-settlement","结算单预览")}</p>')
    result.append(_course_reviews(data.get("course_reviews", ()), post))
    if not data["entity"]:
        result.append('<h3>主体登记</h3><p>KOKOS International Melbourne · 主体待核对</p>'
                      +post("register","","登记 KOKOS 主体")
                      +'<h3 id="kokos-settlement">结算单预览</h3><p>登记 KOKOS 主体后可上传结算单。</p>')
        return "".join([*result,"</div></details></div></section>"])

    result.append('<details><summary>KOKOS 原合同与分成</summary>'
                  f'<h3>主体</h3><p>{_e(data["entity"]["legal_name"])} · 已登记，待核对</p>')
    result.append('<h3>合同原件</h3><p>草稿待双方签署及确认生效日。</p>'
                  +post("contract",_input("upload","合同 PDF",kind="file",extra='accept="application/pdf"'),
                        "保存合同草稿",upload=True))
    if data["contracts"]:
        result.append("<ul>"+"".join(f'<li>{_link(href(agent=ENTITY, document=row["document_uid"]),row["filename"])}'
                                    " · 待核对签署与生效日期</li>" for row in data["contracts"])+"</ul>")
        result.append('<h3>分成核对</h3><p>可按合同附件核对 2026 年 AAIE 85% / KOKOS 15%。保存为待签署和生效日的分成草稿。</p>'
                      +post("share",_input("year","分成年度",2026,kind="number",extra="min=1900 max=9998")
                            +_input("aaie_share","AAIE 分成（%）","85.00",kind="number",extra="step=0.01 min=0.01 max=100")
                            +_input("reference","条款出处","第 8 页附件 1",extra="maxlength=600")
                            +'<label><input type="checkbox" name="reviewed" value="1" required>已逐项核对合同原件</label>',
                            "保存分成核对",contract_uid=data["latest"]["uid"]))
    if data["reviews"]:
        result.append("<ul>"+"".join(f'<li>{_e(row["year"])} 年 · AAIE {_money(row["aaie_basis_points"])}%'
                                    f' · KOKOS {_money(row["kokos_basis_points"])}% · {_e(row["reference"])}'
                                    " · 草稿待激活</li>" for row in data["reviews"])+"</ul>")

    result.append('</details><h3 id="kokos-settlement">结算单预览</h3><p>上传 UTF-8 CSV。'
                  'gross_commission_cents 为 KOKOS 实际收到的院校佣金，以 AUD 整数分填写。'
                  '可提供 external_reference、student_reference、student_name_text、provider_text、program_text。</p>'
                  +post("preview",_input("statement_reference","结算单号",extra="maxlength=100")
                        +_input("period_start","起日",kind="date")+_input("period_end","止日",kind="date")
                        +_input("upload","结算单 CSV",kind="file",extra='accept=".csv,text/csv"'),"保存结算单预览",upload=True))
    if data["previews"]:
        result.append("<ul>"+"".join(f'<li>{_link(href(agent=ENTITY, preview=row["uid"]),row["reference"])}'
                                    f' · {_e(row["period_start"])} 至 {_e(row["period_end"])}</li>'
                                    for row in data["previews"])+"</ul>")
    preview=data["selected"]
    if preview:
        uid=preview["uid"]
        result.append(f'<h3>{_e(preview["reference"])} · 预览</h3><p>'
                      f'{_link(href(agent=ENTITY, document=preview["document_uid"]),"下载原始结算单")}'
                      ' · 金额为预览，匹配留痕不进入正式应收。</p>')
        if not any(row.get("claim_preview") for row in data["matches"].values()):
            result.append("<p>已保留结算凭证。签署版、生效期、递交办公室或计佣基数待确认，AAIE 金额待核对。</p>")
        items=[]
        for row in preview["rows"]:
            number=row["line"]
            match=data["matches"].get(number) or {}
            target=match.get("target")
            identity=" · ".join(_e(row[key]) for key in ("student_reference","student_name_text") if row[key])
            status="已人工匹配（预览）" if target else "待匹配"
            cells=(str(number),_e(row["external_reference"]),identity,_e(row["provider_text"]),
                   _e(row["program_text"]),_money(row["gross_commission_cents"]),_money((match.get("claim_preview") or {}).get("aaie_cents")),status,
                   _link(href(agent=ENTITY, preview=uid,line=number),"核对本行"))
            items.append("<tr>"+"".join(f"<td>{cell}</td>" for cell in cells)+"</tr>")
        labels=("行","参考号","学生","院校","课程","KOKOS 已收（AUD）","AAIE 参考金额（AUD）","状态","操作")
        result.append('<div class="table-wrap"><table><thead><tr>'+
                      "".join(f'<th scope="col">{label}</th>' for label in labels)+
                      "</tr></thead><tbody>"+"".join(items)+"</tbody></table></div>")
        if 1<=line<=len(preview["rows"]):
            result.append(f"<h3>人工核对第 {line} 行</h3>")
            match=data["matches"].get(line) or {}
            current=match.get("target")
            if match:
                label=(f'{_e(current["student_name"])} · {_e(current["institution"])} · {_e(current["course"])}'
                       if current else "匹配已撤回")
                result.append(f'<p>{label} · 核对依据 {_e(match["note"])}</p>')
            result.append('<form method="get" action="/revenue/master-agent" class="revenue-action-form">'
                          f'<input type="hidden" name="kokos" value="1"><input type="hidden" name="agent" value="{ENTITY}"><input type="hidden" name="preview" value="{_e(uid)}">'
                          f'<input type="hidden" name="line" value="{line}">'
                          +_input("student","CRM 学生编号",data["student"],extra="maxlength=32")
                          +'<button type="submit">查询 CRM 课程</button></form>')
            fixed={"preview_uid":uid,"line":line,"revision":match.get("uid","")}
            review_fields=(_input("note","核对依据",extra="maxlength=600")
                           +'<label><input type="checkbox" name="reviewed" value="1" required>已比对原单与 CRM 记录</label>')
            if data["options"]:
                options="".join(f'<option value="{_e(option["component_uid"])}">'
                                f'{_e(option["student_name"])} · {_e(option["institution"])} · {_e(option["course"])}'
                                f' · 申请轮次 {_e(option["application_cycle_id"])}'
                                f' · {_e(option["submission_channel"] or "通道待核对")}</option>'
                                for option in data["options"])
                result.append(post("match",'<label>CRM 课程<select name="component_uid" required>'
                                   '<option value="">请选择课程</option>'+options+"</select></label>"+review_fields,
                                   "保存人工匹配",**fixed,student=data["student"],decision="match"))
            elif data["student"]:
                result.append("<p>该编号没有可核对的院校课程。</p>")
            if current:
                result.append(post("match",review_fields,"撤回匹配",**fixed,decision="unmatch"))
    return "".join([*result,"</div></details></div></section>"])


def _select(name, label, options, current=""):
    tags = "".join(f'<option value="{_e(key)}"{" selected" if current==key else ""}>{_e(text)}</option>'
                   for key, text in options.items())
    return f'<label>{_e(label)}<select name="{name}">{tags}</select></label>'


def _course_reviews(rows, post):
    out = ['<section id="kokos-course-reviews"><h3>大学、预科与研究生递交渠道核对</h3>'
           '<p>按申请周期、院校和课程段保存。这里只记录凭证及实际渠道。'
           'Guangzhou 或办公室未确认的课程须先核实合同覆盖。</p>']
    registration = (_input("cycle_id", "申请周期编号", kind="number", extra='min="1"')
                    + _input("evidence_id", "CRM 凭证编号", kind="number", extra='min="1"')
                    + _input("institution", "院校") + _input("course", "课程段")
                    + _select("office", "凭证所载办公室", OFFICES, "pending")
                    + _input("evidence_note", "凭证出处", extra='maxlength="600"'))
    out.append("<details><summary>新增待核对课程</summary>"
               + post("course-evidence", registration, "保存为待核对") + "</details>")
    pending = sum(not row["decision"] or row["decision"]["channel"]=="pending" for row in rows)
    out.append(f"<p>{len(rows)} 个凭证课程段 · {pending} 条待核对</p>")
    for row in rows:
        decision = row["decision"] or {}
        channel = decision.get("channel", "pending")
        choices = CHANNELS if row["office"]!="pending" else {k:v for k,v in CHANNELS.items() if k!="kokos"}
        fields = (_select("channel", "实际递交渠道", choices, channel)
                  + _input("submitted_on", "实际递交日期", decision.get("submitted_on",""),
                           kind="date", required=False)
                  + _input("decision_note", "递交核对依据", extra='maxlength="600"')
                  + '<label><input type="checkbox" name="reviewed" value="1" required> 已核对该课程段及递交凭证</label>')
        out.append(f'<details><summary>{_e(row["student_id"])} · {_e(row["institution"])} · {_e(row["course"])}'
                   f' · {_e(OFFICES[row["office"]])} · {_e(CHANNELS[channel])}</summary>'
                   f'<p>申请周期 #{row["cycle_id"]} · CRM 凭证 #{row["evidence_id"]} · {_e(row["note"])}</p>'
                   + post("course-review", fields, "保存渠道核对", review_uid=row["uid"], revision=decision.get("uid", ""))
                   + '</details>')
    return "".join([*out, "</section>"])

def _contract_status(contract, today):
    if not contract["activation"]:
        return "草稿，待核对签署与日期"
    if today > contract["effective_to"]:
        return "已失效"
    if today < contract["effective_from"]:
        return "已签署，未到生效日"
    return "已生效"


def _agent_summary(contracts, students, has_legacy_draft):
    today = date.today().isoformat()
    active = [row for row in contracts if _contract_status(row, today) == "已生效"]
    if len(active) > 1:
        status, dates, rate = f"{len(active)} 份合同已生效", "见历史版本", "见历史版本"
    elif current := (active[0] if active else max(contracts, key=lambda row: row["version"], default=None)):
        status = _contract_status(current, today)
        dates = f'{current["effective_from"]} 至 {current["effective_to"]}'
        rate = f'{_money(current["rate_basis_points"])}%'
    else:
        status = "原件待核对" if has_legacy_draft else "暂无合同版本"
        dates = rate = "—"
    count = sum(group["students"] for group in students["groups"])
    if students["search"]:
        count_label = "符合条件的学生"
    else:
        count_label = "学生人数"
    metrics = (("合同状态",status),("有效期",dates),("佣金比例",rate),(count_label,f"{count} 人"))
    return '<dl class="master-agent-metrics">' + "".join(
        f"<div><dt>{label}</dt><dd>{_e(value)}</dd></div>" for label,value in metrics
    ) + "</dl>"


def _agent_upload(agent, post, expanded):
    out = [f'<details id="master-agent-management" class="master-agent-disclosure master-agent-primary"'
           f'{" open" if expanded else ""}><summary>上传合同</summary>'
           '<div class="master-agent-disclosure-body master-agent-upload">']
    if not agent.get("registered", True):
        return "".join([*out, "<p>登记 KOKOS 主体后可上传合同版本。</p></div></details>"])
    form = ('<div class="master-agent-upload-file">'
            + _input("upload","合同 PDF",kind="file",extra='accept="application/pdf"')
            + '</div><div class="master-agent-upload-row">'
            + _input("effective_from","生效日期",kind="date")
            + _input("effective_to","失效日期",kind="date")
            + _input("rate","佣金比例（%）",kind="number",extra='min="0.01" max="100" step="0.01"')
            + '</div><div class="master-agent-upload-row master-agent-upload-basis">'
            + _select("basis","计佣基数",BASES)
            + _input("basis_note","条款出处和说明",extra='maxlength="600"')
            + _select("office_scope","合同覆盖办公室",OFFICE_OPTIONS)
            + '</div><details class="master-agent-optional"><summary>适用范围与备注</summary>'
            '<div class="master-agent-upload-row">'
            + _input("provider","限定院校",required=False,extra='maxlength="200"')
            + _input("course","限定课程段",required=False,extra='maxlength="200"')
            + _input("contract_notes","备注",required=False,extra='maxlength="600"')
            + '</div></details>')
    out.append(post("agent-contract",form,"保存合同草稿",upload=True,
                    back_url=href(agent=agent["uid"]),agent_uid=agent["uid"]))
    return "".join([*out, "</div></details>"])


def _agent_history(agent, contracts, post, expanded):
    out = [f'<details class="master-agent-disclosure" id="master-agent-history"{" open" if expanded else ""}>'
           '<summary>历史版本<span aria-hidden="true" class="master-agent-toggle"></span></summary>'
           '<div class="master-agent-disclosure-body">']
    if not contracts:
        out.append("<p>暂无合同版本。</p>")
    today = date.today().isoformat()
    for row in contracts:
        activation = row["activation"]
        state = _contract_status(row, today)
        out.append(f'<details><summary>第 {row["version"]} 版 · {state}</summary>'
                   f'<p>{_e(row["effective_from"])} 至 {_e(row["effective_to"])} · {_money(row["rate_basis_points"])}% '
                   f'· {_e(BASES[row["basis"]])} · {_e(row["basis_note"])}</p>'
                   f'<p>{_e(row["notes"])}</p>'
                   + _link(href(agent=agent["uid"],agent_document=row["document_uid"]),row["filename"]))
        if activation:
            out.append("<p>" + _link(href(agent=agent["uid"],agent_document=activation["signed_document_uid"]),"双方签署 PDF") + "</p>")
        else:
            signed = (_input("upload","双方签署 PDF",kind="file",extra='accept="application/pdf"')
                      + _input("signed_on","双方签署日期",kind="date")
                      + '<label><input type="checkbox" name="both_signed" value="1" required> 已逐项核对双方签署</label>'
                      + '<label><input type="checkbox" name="dates_confirmed" value="1" required> 已核对首尾日期和合同适用范围</label>')
            out.append(post("agent-activate",signed,"确认签署并启用此版本",upload=True,contract_uid=row["uid"]))
        out.append("</details>")
    return "".join([*out,"</div></details>"])

def _agent_students(data, expanded):
    result = [f'<details id="master-agent-students" class="master-agent-disclosure master-agent-primary"'
              f'{" open" if expanded else ""}><summary>查看名单</summary><div class="master-agent-disclosure-body">'
              '<form method="get" action="/revenue/master-agent#master-agent-students" class="revenue-action-form">'
              '<input type="hidden" name="kokos" value="1"><input type="hidden" name="section" value="students">'
              + f'<input type="hidden" name="agent" value="{_e(data["agent"])}">'
              + _input("student_search", "学生姓名或编号", data["search"], required=False, extra='maxlength="120"')
              + '<button type="submit">查询代理学生</button></form>'
              '<p>仅统计已填写具体代理的 Offer。每个代理内按学生编号去重。'
              '同一学生在同一代理有两种状态的 Offer 时，两栏各计一人，总人数只计一次。</p>']
    for group in data["groups"]:
        result.append(f'<p>学生 {group["students"]} 人 · 已确认 {group["confirmed"]} 人'
                      f' · 待核对 {group["pending"]} 人 · Offer {len(group["offers"])} 份</p>')
        if not group["offers"]:
            continue
        result.append('<div class="revenue-table-scroll"><table><thead><tr>'
                      '<th>学生姓名</th><th>学生编号</th><th>院校</th><th>课程</th>'
                      '<th>Offer</th><th>递交日期</th><th>核对状态</th></tr></thead><tbody>')
        for row in group["offers"]:
            result.append('<tr>'
                          + "".join(f'<td>{_e(row[key] or "—")}</td>'
                                    for key in ("name","student","institution","course"))
                          + f'<td>#{row["offer_id"]}</td><td>{_e(row["date"] or "—")}</td>'
                            f'<td>{"已确认" if row["confirmed"] else "待核对"}</td></tr>')
        result.append('</tbody></table></div>')
    if not any(group["offers"] for group in data["groups"]):
        result.append('<p>没有符合条件的代理 Offer。</p>')
    return "".join([*result, "</div></details>"])


def _agent_receivables(data, students, post, expanded):
    result = [f'<details id="master-agent-receivables"{" open" if expanded else ""}>'
              '<summary>计佣与应收</summary>']
    rows = data.get("receivables", ())
    if rows:
        result.append('<div class="revenue-table-scroll"><table><thead><tr><th>学生编号</th><th>院校与课程</th>'
                      '<th>年度／期次</th><th>计佣基数与比例</th><th>应收</th>'
                      '<th>计佣凭证</th></tr></thead><tbody>')
        for row in rows:
            result.append(f'<tr><td>{_e(row["student_id"])} · Offer #{row["offer_id"]}</td>'
                          f'<td>{_e(row["institution"])} · {_e(row["course"])}</td>'
                          f'<td>{row["year"]}／{row["phase"]}</td>'
                          f'<td>A$ {_money(row["basis_cents"])} × {_money(row["rate_basis_points"])}%</td>'
                          f'<td>A$ {_money(row["receivable_cents"])}</td>'
                          f'<td>{_e(BASES[row["basis"]])} #{row["proof_id"]} · '
                          f'{_e(row["proof_date"])} · 合同版本 {row["contract_version"]}</td></tr>')
        result.append("</tbody></table></div>")
    else:
        result.append("<p>暂无 Master Agent 应收。</p>")
    for row in data.get("pending", ()):
        result.append(f'<p>Offer #{row["offer_id"]} · {row["year"]} 年第 {row["phase"]} 期'
                      f' · {_e(row["reason"])}</p>')

    offers = [row for group in students["groups"] for row in group["offers"] if row["course"]]
    if offers:
        labels = {str(row["offer_id"]): f'#{row["offer_id"]} · {row["name"] or row["student"]} · '
                                       f'{row["institution"]} · {row["course"]}' for row in offers}
        fields = (_select("offer_id", "Offer", {"": "请选择", **labels})
                  + _input("year", "计佣年度", date.today().year, kind="number", extra="min=1900 max=9998")
                  + _input("phase", "期次", 1, kind="number", extra="min=1 max=99")
                  + _input("claim_on", "合同适用日期", kind="date")
                  + _select("basis", "计佣基数", {"": "请选择", **BASES})
                  + _input("basis_amount", "凭证金额（AUD）", kind="number", extra="min=0.01 step=0.01")
                  + _input("proof_id", "计佣凭证编号", kind="number", extra="min=1")
                  + _input("proof_date", "凭证日期", kind="date")
                  + '<p>学费凭证使用 CRM 学生附件编号。按代理实收佣金计佣时，使用已核对的结算单明细编号。</p>'
                  + '<label><input name="reviewed" type="checkbox" value="1" required>'
                    '已核对学生、课程、期次、凭证金额及合同申领条件</label>')
        result.append(post("agent-commission-evidence", fields, "确认凭证并检查应收"))
    else:
        result.append("<p>请先在 Offer 中保存该代理和课程段。</p>")
    return "".join([*result, "</details>"])


def _claim_lookup(result, agent_uid):
    values = result or {}
    body = ('<section>'
            '<form method="get" action="/revenue/master-agent" class="revenue-action-form">'
            '<input type="hidden" name="kokos" value="1">'
            + f'<input type="hidden" name="agent" value="{_e(agent_uid)}">'
            + _input("claim_student","学生编号",values.get("student",""),extra='maxlength="32"')
            + _input("claim_offer","Offer 编号",values.get("offer",""),kind="number",extra='min="1"')
            + _input("claim_date","合同条款适用日期",values.get("date",""),kind="date")
            + '<button type="submit">核对申领依据</button></form>')
    if result:
        rule = result.get("rule")
        if rule:
            body += (f'<p>已匹配已签署合同第 {_e(rule["version"])} 版 · '
                     f'{_money(rule["rate_basis_points"])}% · {_e(BASES[rule["basis"]])}。'
                     '请按合同核对实际计佣金额和申领凭证。</p>')
        else:
            body += '<p>待核对实际递交渠道、课程归属、合同范围或适用日期。</p>'
    return body + "</section>"
