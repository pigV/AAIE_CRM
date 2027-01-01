"""HTML and Excel views over the same filtered school commission report."""

from html import escape
from io import BytesIO

from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill

from revenue.school_commission_report import AMOUNTS, GROUPS, LABELS, URL

TITLE = "学校佣金报表"
DETAIL = (
    ("school","学校"),("payer","付款方"),("student_id","学生编号"),("student","学生"),
    ("year","计佣年度"),("phase","期次"),("channel","结算方式"),("origin","归属日期"),("claim_date","申领日"),
    ("invoice_date","发票／RCTI 日"),("last_paid","最后到账或冲减日"),
    *zip(AMOUNTS,LABELS),("pending_amount","待分配或参考金额"),
    ("status","状态"),("note","说明"),("reference","单号或流水"),("source","来源"),
)
AMOUNT_FIELDS = (*AMOUNTS,"pending_amount")


def _e(value):
    return escape("" if value is None else str(value),quote=True)


def _amount(cents):
    return "—" if cents is None else f"{cents/100:,.2f}"


def _link(url, label):
    return f'<a href="{_e(url)}">{_e(label)}</a>'


def _select(name, label, options, current):
    items="".join(f'<option value="{_e(value)}"' + (" selected" if value==current else "")
                  + f'>{_e(text)}</option>' for value,text in options)
    return f'<label>{_e(label)}<select name="{name}">{items}</select></label>'


def _input(name, label, value, input_type="text"):
    return f'<label>{_e(label)}<input type="{input_type}" name="{name}" value="{_e(value)}"></label>'


def _table(headings, rows):
    return ('<div class="table-wrap"><table><thead><tr>'
            +"".join(f'<th scope="col">{_e(label)}</th>' for label in headings)
            +"</tr></thead><tbody>"
            +"".join("<tr>"+"".join(f"<td>{value}</td>" for value in row)+"</tr>" for row in rows)
            +"</tbody></table></div>")


def _detail_value(line, key):
    if key == "source":
        return _link(line[key], "查看来源") if line[key] else "—"
    if key in AMOUNT_FIELDS:
        return f'<span class="revenue-report-fixed">{_amount(line[key])}</span>'
    if key == "student_id":
        return f'<span class="revenue-report-fixed">{_e(line[key] or "—")}</span>'
    if key == "channel" and line["kind"] == "master_agent":
        return f'<span class="revenue-report-agent">{_e(line[key])}</span>'
    return _e(line[key] or "—")


def render(filters, data):
    selects=[_select(field,label,[("",f"全部{label}"),*((value,value) for value in sorted(
              set(data[options]) | ({current} if current else set())))],current)
             for field,label,options,current in (
                 ("school","学校","schools",filters.school),("payer","付款方","payers",filters.payer))]
    form=(f'<form method="get" action="{URL}" class="revenue-action-form">'
          '<input type="hidden" name="school_report" value="1">'
          +_input("start","归属起日",filters.start,"date")+_input("end","统计截止日",filters.end,"date")
          +"".join(selects)+_input("student","学生姓名或编号",filters.student)
          +_input("year","计佣年度",filters.year)
          +_select("phase","期次",[("","全部期次"),*((value,f"第 {value} 期" if value.isdecimal()
                   else "首年" if value in {"first_year","year_1"} else value)
                   for value in sorted(set(data["phases"]) | ({filters.phase} if filters.phase else set())))],
                   filters.phase)
          +_select("group","汇总方式",GROUPS.items(),filters.group)
          +'<button type="submit">查询</button></form>')
    summary_rows=[(_e(period),*(_amount(values[k]) for k in AMOUNTS)) for period,values in data["groups"]]
    summary_rows.append(("其中维州 RCTI",*(_amount(data["rcti_total"][key]) for key in AMOUNTS)))
    summary_rows.append(("合计",*(_amount(data["total"][key]) for key in AMOUNTS)))
    summary=_table(("归属期间（AUD）",*LABELS),summary_rows)
    size=60
    start=(filters.page-1)*size
    items=[[_detail_value(line,key) for key,_ in DETAIL] for line in data["rows"][start:start+size]]
    detail=(_table((label for _,label in DETAIL),items) if items else "<p>暂无符合条件的记录。</p>")
    previous=_link(filters.href(page=filters.page-1),"上一页") if filters.page>1 else ""
    more=_link(filters.href(page=filters.page+1),"下一页") if start+size<len(data["rows"]) else ""
    return (f'<link rel="stylesheet" href="/assets/revenue.css"><section class="revenue-panel"><h2>{TITLE}</h2>'
            f'<p>{_link(URL+"?school=1","学校佣金对账")} · {_link(filters.href(format="xlsx",page=1),"导出 Excel")}</p>'
            +form+'<p>金额为 AUD。按当前凭证核实的归属期间汇总，到账和冲减按实际交易日截至所选日期。'
            '紫色标签表示 Master Agent。代理应收按登记日计入应收。'
            '未收仅统计已开票或已确认 RCTI 且可核对的余额。各金额是同一笔佣金的不同阶段。'
            '历史待核对、待分配银行款和 ACT 初始核价的参考金额只在明细列示。</p>'
            +summary+f'<h3>明细（{len(data["rows"]):,} 条）</h3>'+detail+f'<p>{previous} {more}</p></section>')


def _append(sheet, values, currency_indices=()):
    sheet.append(values)
    for cell in sheet[sheet.max_row]:
        if isinstance(cell.value,str):
            cell.data_type="s"
        if cell.column in currency_indices:
            cell.number_format='#,##0.00;[Red]-#,##0.00'


def workbook(filters, data):
    book=Workbook()
    summary=book.active
    summary.title="汇总"
    _append(summary,("起日",filters.start,"截止日",filters.end,"币种","AUD"))
    _append(summary,("学校",filters.school or "全部","付款方",filters.payer or "全部",
                     "学生",filters.student or "全部","计佣年度",filters.year or "全部",
                     "期次",filters.phase or "全部","期间",GROUPS[filters.group]))
    _append(summary,("归属期间",*LABELS))
    for cell in summary[3]:
        cell.font=Font(bold=True)
    for period, values in [*data["groups"],("其中维州 RCTI",data["rcti_total"]),("合计",data["total"])]:
        _append(summary,(period,*(values[key]/100 for key in AMOUNTS)),range(2,7))
    summary.freeze_panes="B4"
    detail=book.create_sheet("明细")
    _append(detail,tuple(label for _,label in DETAIL))
    for cell in detail[1]:
        cell.font=Font(bold=True)
    currency={index for index,(key,_) in enumerate(DETAIL,1) if key in AMOUNT_FIELDS}
    channel = next(index for index,(key,_) in enumerate(DETAIL,1) if key == "channel")
    for row in data["rows"]:
        _append(detail,tuple(row[key]/100 if key in AMOUNT_FIELDS and row[key] is not None else row[key]
                             for key,_ in DETAIL),currency)
        if row["kind"] == "master_agent":
            cell = detail.cell(detail.max_row, channel)
            cell.font = Font(color="FF5B218A", bold=True)
            cell.fill = PatternFill("solid", fgColor="FFF2E8FF")
    detail.freeze_panes="E2"
    detail.auto_filter.ref=detail.dimensions
    for sheet in (summary,detail):
        for column in sheet.iter_cols():
            sample=column[:150]
            sheet.column_dimensions[column[0].column_letter].width=min(48,max(
                14,max((len(str(cell.value or ""))*1.5+2 for cell in sample),default=0)))
    with BytesIO() as output:
        book.save(output)
        return output.getvalue()
