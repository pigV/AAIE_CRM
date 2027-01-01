"""Student commission tuition review, using the existing CRM form styles."""
from datetime import date
from html import escape
import json

from revenue.commission_tuition import (
    BASES, GRADE_OPTIONS, PERIODS, _source_rows, campus_for_year, contract_choices, history, source_revision, student_components,
)


def _esc(value):
    return escape(str(value), quote=True)


def _aud(cents):
    return f"AUD {cents / 100:,.2f}" if cents is not None else "待核对"


def _input(name, value):
    return f'<input type="hidden" name="{name}" value="{_esc(value)}">'


def _options(items, current):
    return "".join(f'<option value="{_esc(key)}"{" selected" if str(key)==str(current) else ""}>{_esc(label)}</option>'
                   for key,label in items)


def _select(name, label, items, current):
    return f'<label>{label}<select name="{name}">{_options(items,current)}</select></label>'


def render_review(db, student_id, query, csrf, token, simulation, *, can_edit=False):
    root=f"/students/{student_id}/commission-tuition"
    components=student_components(db,student_id)
    if not components:
        return '<section class="panel"><h2>学生计佣学费</h2><p>暂无可核对的主课或语言课程。</p></section>'
    chosen=(query.get("component") or [components[0]["uid"]])[0]
    component=next((row for row in components if row["uid"]==chosen),components[0])
    choices=contract_choices(db,component,simulation)
    contract_id=(query.get("contract") or [""])[0]
    selected=next((row for row in choices if row["uid"]==contract_id),None)
    year_text=(query.get("fee_year") or [(component.get("deferred_start") or date.today().isoformat())[:4]])[0]
    year=int(year_text) if len(year_text)==4 and year_text.isascii() and year_text.isdigit() else date.today().year
    default="whole_course" if component["kind"]=="language" else "year_1"
    period=(query.get("period") or [selected["period"] if selected else default])[0]
    if period not in PERIODS or component["kind"]=="language":
        period=default
    grade=(query.get("grade") or [""])[0] if component["kind"]=="main" else ""
    grade=grade if grade in GRADE_OPTIONS else ""
    titles=[(row["uid"],f'{row["school_name"] or ""} · {row["course_name"]} · 申请周期 {row["application_cycle_id"]}')
            for row in components]
    contract_labels=[("", "请选择合同版本"), *((row["uid"],f'{row["dates"][0]} 至 {row["dates"][1] or "未设到期"} · '
                                                +PERIODS.get(row["period"],row["period"])) for row in choices)]
    html=f'''<section class="panel"><h2>学生计佣学费</h2>
       <form action="{root}" method="get" class="stack-form">
         {_select("component","学生课程",titles,component["uid"])}
         <label>学费年度<input name="fee_year" type="number" min="2000" max="2099" value="{year}" required></label>
         {_select("grade","入读年级", [("", "语言课或待核对"),*((g,g) for g in GRADE_OPTIONS)],grade)}
         {_select("period","学费周期",PERIODS.items(),period)}
         {_select("contract","适用合同",contract_labels,contract_id)}
         <button type="submit">查看所选学费</button>
       </form>'''
    campus=campus_for_year(db,component,year)
    html+=f'<p>本年度校区：{_esc(campus or "未登记")}</p>'
    sources=_source_rows(db,component,year,grade,period)
    records=history(db,component["uid"],year,period,simulation)
    previous=json.loads(records[0]["after_json"]) if records else {}
    same_grade=previous.get("grade")==grade
    fresh=(same_grade and previous.get("source_revision")==source_revision(component,sources)
           and any(row["uid"]==previous.get("contract_uid") and row["revision"]==previous.get("contract_revision")
                   for row in choices))
    legacy_values=previous.get("amounts",{}) if same_grade else {}
    catalog=sources["catalog"] or {}
    catalog_text=_aud(catalog.get("cents"))
    if catalog.get("status")=="conflict":
        catalog_text="同年同年级费表金额冲突"
    elif catalog.get("status")=="campus_required":
        catalog_text="费表按校区收费，待核对本年度实际校区"
    elif catalog.get("status")=="period_required":
        catalog_text="来源未核实为全年学费"
    elif catalog.get("source_type"):
        label="官网" if catalog["source_type"]=="official_school_website" else "手录费表"
        catalog_text+=f" · {label}"
        url=catalog.get("source_url")
        if url and url.startswith(("http://","https://")):
            catalog_text+=f' · <a href="{_esc(url)}" rel="noopener noreferrer" target="_blank">来源</a>'
    documents="<br>".join(f'{item["kind"].upper()} · {_aud(item["cents"])} · 原件 #{item["document_id"]}'
                          + ("" if item["current"] else " · 待重新核对") for item in sources["documents"])
    payable=legacy_values.get("payable",{})
    paid=legacy_values.get("paid",{})
    display=lambda item: _aud(item.get("cents")) + (f' · {_esc(item["reference"])}' if item.get("reference") else "")
    difference = ""
    if payable and paid:
        delta = payable["cents"] - paid["cents"]
        difference = (f"<p>应付与实付差额：{'超付' if delta < 0 else '待付' if delta > 0 else ''} "
                      f"{_aud(abs(delta))}</p>")
    reviewed=(_aud(previous.get("cents"))+" · "+_esc(BASES.get(previous.get("basis"),""))
              if fresh and previous.get("cents") is not None else "待核对")
    if same_grade and previous.get("cents") is not None and not fresh:
        reviewed+=f' · 旧确认 {_aud(previous["cents"])}，来源已变化'
    html+=f'''<dl><dt>1. 官网或手录公示学费</dt><dd>{catalog_text}</dd>
         <dt>2. Offer／CoE 所列学费</dt><dd>{documents or "待核对"}</dd>
         <dt>3. 学生实际应付学费</dt><dd>{display(payable)}</dd>
         <dt>4. 学校实际已收学费</dt><dd>{display(paid)}</dd>
         <dt>5. 合同认可的计佣学费</dt><dd>{reviewed}</dd></dl>{difference}'''
    if records:
        lines=[]
        for record in records:
            info=json.loads(record["after_json"])
            amounts=info["amounts"]
            lines.append(f'<li>{_esc(record["occurred_at"])} · {_esc(info["grade"] or "语言课")} · '
                         f'应付 {_aud(amounts.get("payable",{}).get("cents"))} · '
                         f'已付 {_aud(amounts.get("paid",{}).get("cents"))} · '
                         f'计佣 {_aud(info["cents"])} · {_esc(info["review_reason"])}</li>')
        html+='<details><summary>历次学费确认及更正</summary><ul>'+"".join(lines)+'</ul></details>'
    if can_edit:
        fields=[]
        for name,label,item in (("payable","实际应付",payable),("paid","学校实际已收",paid)):
            value=f'{item["cents"]/100:.2f}' if item.get("cents") is not None else ""
            fields.append(f'''<fieldset><legend>{label}</legend>
              <label>AUD 金额<input name="{name}_amount" inputmode="decimal" value="{value}"></label>
              <label>学校凭证编号或来源<input name="{name}_reference" maxlength="240" value="{_esc(item.get("reference",""))}"></label>
              <label>CRM 附件编号（选填）<input name="{name}_document" inputmode="numeric" value="{_esc(item.get("document_id") or "")}"></label></fieldset>''')
        bases=[("", "仅登记应付／实付，计佣待核对")]+[(key,BASES[key]) for key in (selected["allowed"] if selected else ())]
        original_options=[("", "请选择")] + [(item["document_id"],f'{item["kind"].upper()} #{item["document_id"]} · {_aud(item["cents"])}')
                                             for item in sources["documents"] if item["current"]]
        revision=selected["revision"] if selected else ""
        html+=f'''<form action="{root}" method="post" class="stack-form">
           {_input("csrf",csrf)}{_input("idempotency_key",token)}
           {_input("component",component["uid"])}{_input("fee_year",year)}{_input("grade",grade)}
           {_input("period",period)}{_input("contract",contract_id)}{_input("contract_revision",revision)}
           {_input("source_revision",source_revision(component,sources))}{_input("previous_revision",previous.get("uid",""))}
           {"".join(fields)}
           {_select("basis","合同认可金额从哪里取",bases,previous.get("basis",""))}
           {_select("source_document","采用的 Offer／CoE 原件",original_options,previous.get("source_document",""))}
           <label>合同另行核定金额（AUD）<input name="contract_amount" inputmode="decimal"></label>
           <label>适用日期<input name="effective_on" type="date" value="{_esc(component.get("deferred_start") if period != "each_year" and component.get("deferred_start") else previous.get("effective_on") or "")}" required></label>
           <label>已确认合同条款位置<input name="clause_reference" maxlength="600" value="{_esc(previous.get("clause_reference",""))}"></label>
           <label>差异核对或更正原因<textarea name="review_reason" maxlength="600" required></textarea></label>
           <label><input type="checkbox" name="reviewed" value="1" required>我已逐项核对金额、凭证与合同</label>
           <button class="primary" type="submit">保存学费核对结果</button>
           </form>'''
    return html+"</section>"
