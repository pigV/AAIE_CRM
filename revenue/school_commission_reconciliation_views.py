"""School finance reconciliation lists, source links and review history."""

from html import escape
from revenue.school_commission_reconciliation import FILTERS, href


def _e(value):
    return escape("" if value is None else str(value),quote=True)


def _money(value):
    return "—" if value is None else f"AUD {value/100:,.2f}"


def _anchor(url,label):
    return f'<a href="{_e(url)}">{_e(label)}</a>' if url else ""


def render(rows, query, csrf, token, error=""):
    current, search, record, page = query
    flags={code for code in FILTERS if code!="all"}
    notice=f'<p role="alert">{_e(error)}</p>' if error else ""
    nav=" · ".join(_anchor(href(filter=key,q=search),label) for key,label in FILTERS.items())
    header=(f'<section class="revenue-panel"><h1>学校佣金对账与异常</h1>{notice}'
            f'<p>{_anchor("/revenue/reconciliation","返回通用对账")} · '
            f'{_anchor("/revenue/school-commission-history","历史核对凭证")}</p>'
            f'<nav aria-label="学校对账筛选">{nav}</nav>'
            f'<form method="get" action="/revenue/reconciliation"><input type="hidden" name="school" value="1">'
            f'<input type="hidden" name="filter" value="{_e(current)}">'
            f'<label>学生、付款方、单据或流水号<input name="q" value="{_e(search)}" maxlength="120"></label>'
            '<button type="submit">查询</button></form>')
    if record:
        selected=next((row for row in rows if row["key"]==record),None)
        if selected:
            return header+_detail(selected,csrf,token,current,search)+"</section>"
        return header+'<p role="status">找不到所选对账明细，请刷新列表。</p></section>'
    matches=[row for row in rows if (current=="all" or current in row["flags"]) and (
                not search or search.casefold() in " ".join(str(row.get(k) or "") for k in
                    ("student","party","reference","period","claim_number")).casefold())]
    start=(page-1)*50
    items=[]
    for row in matches[start:start+50]:
        detail=href(filter=current,q=search,record=row["key"])
        statuses="、".join(FILTERS[flag] for flag in FILTERS if flag in row["flags"] & flags)
        cells=(row["party"],row["student"],row["period"],row["stage"],
               _money(row["expected"]),_money(row["claimed"]),_money(row["billed"]),_money(row["received"]),
               _money(row.get("unapplied",row["balance"])),row.get("due") or "—",statuses)
        items.append("<tr>"+"".join(f"<td>{_e(value)}</td>" for value in cells)+
                     f'<td>{_anchor(detail,row["reference"] or "查看明细")}</td></tr>')
    if not items:
        listing="<p>暂无符合条件的学校佣金对账明细。</p>"
    else:
        headings=("付款方","学生或账户","年度／期次","阶段","计佣或预计","申领","发票／RCTI",
                  "净到账","未收或待分配","到期日","核对事项","单据／流水")
        listing=('<div class="table-wrap"><table><thead><tr>'+"".join(f"<th>{h}</th>" for h in headings)
                 +"</tr></thead><tbody>"+"".join(items)+"</tbody></table></div>")
    pages=[]
    if page>1:
        pages.append(_anchor(href(filter=current,q=search,page=page-1),"上一页"))
    if start+50<len(matches):
        pages.append(_anchor(href(filter=current,q=search,page=page+1),"下一页"))
    return header+listing+("<p>"+" · ".join(pages)+"</p>" if pages else "")+"</section>"


def _detail(row,csrf,token,current,search):
    links=[_anchor(href(filter=current,q=search),"返回结果"),_anchor(row["source"],"查看原业务记录")]
    if row.get("cash_link") and row["cash_link"]!=row["source"]:
        links.append(_anchor(row["cash_link"],"打开收款与核销"))
    if row.get("bank_evidence") and row.get("cash_link"):
        from urllib.parse import urlencode

        links.append(_anchor(row["cash_link"]+"&"+urlencode({"evidence":row["bank_evidence"]}),"查看流水原件"))
    if row.get("contract"):
        from revenue.institution_commission_draft_views import ROOT

        if row["kind"]=="vic" or row["source"].startswith(ROOT+"/"):
            from urllib.parse import quote

            links.append(_anchor(ROOT+"/"+quote(row["contract"],safe=""),"查看适用合同"))
    html=(f'<h2>{_e(row["reference"])} · {_e(row["stage"])}</h2>'
          f'<p>{_e(row["party"])} · {_e(row["student"])} · {_e(row["period"])}</p>'
          f'<p>{" · ".join(link for link in links if link)}</p>')
    basis=row.get("selection_basis") or {}
    if basis.get("cents") is not None:
        html+=f'<p>已确认计佣学费 {_money(basis["cents"])}</p>'
    values=(("计佣或预计",_money(row["expected"])),("申领",_money(row["claimed"])),
            ("发票／RCTI",_money(row["billed"])),("净到账",_money(row["received"])),
            ("待分配" if "unapplied" in row else "未收",_money(row.get("unapplied",row["balance"]))))
    html+="<dl>"+"".join(f"<dt>{name}</dt><dd>{_e(amount)}</dd>" for name,amount in values)+"</dl>"
    if row.get("due"):
        html+=f'<p>到期日 {_e(row["due"])}</p>'
    if row.get("claim_number"):
        html+=f'<p>原申领单号 {_e(row["claim_number"])}</p>'
    if row.get("correction"):
        html+=f'<p role="status">{_e(row["correction"])}</p>'
    if row.get("suggestion"):
        html+=(f'<p>匹配建议：{_e(row["suggestion"])}。请在原收款页面确认分配。</p>')
    if row["payments"]:
        html+="<h3>逐笔分配</h3><ul>"+''.join(
            f'<li>{_e(p["received_date"])} · {_e(p["external_reference"])} · {_money(p["invoice_cents"])}</li>'
            for p in row["payments"]
        )+"</ul>"
    if recon:=row.get("reconciliation"):
        html+=(f'<p>核销编号 {_e(recon["uid"])} · {_e(recon["confirmed_at"])} · 核对人 #{_e(recon.get("confirmed_by"))}</p>'
               f'<p>{_e(recon.get("note"))}</p>')
    if row.get("notes"):
        html+="<h3>原单核对记录</h3><ul>"+''.join(
            f'<li>{_e(item.get("recorded_at") or item.get("at"))} · #{_e(item.get("actor"))} · {_e(item.get("note"))}</li>'
            for item in row["notes"]
        )+"</ul>"
    if row["reviews"]:
        labels={"expected":"计佣或预计","claimed":"申领","billed":"发票或 RCTI","received":"净到账",
                "balance":"未收","unapplied":"待分配"}
        entries=[]
        for review in row["reviews"]:
            transition=[]
            before=review.get("before") or {}
            for key,label in labels.items():
                after=review["after"].get(key)
                if before.get(key)!=after:
                    transition.append(f'{label} {_money(before.get(key))} → {_money(after)}')
            entries.append(f'<li>{_e(review["at"])} · #{_e(review["actor"])} · {_e(review["note"])}'
                           f'<p>{_e(" · ".join(transition))}</p></li>')
        message="本版已核对" if row["review_current"] else "业务资料已变更，请复核本版"
        html+=f'<h3>对账留痕</h3><p>{message}</p><ul>{"".join(entries)}</ul>'
    if row["flags"] & {"overdue","receipt","short","excess","unmatched","correction"}:
        action=href(filter=current,q=search,record=row["key"])
        html+=f'''<form method="post" action="{_e(action)}" class="revenue-action-form">
           <input type="hidden" name="csrf" value="{_e(csrf)}">
           <input type="hidden" name="idempotency_key" value="{_e(token)}">
           <input type="hidden" name="basis" value="{_e(row["basis"])}">
           <label>异常核对或更正说明<textarea name="note" maxlength="600" required></textarea></label>
           <label><input type="checkbox" name="reviewed" value="1" required>已核对原记录与凭证</label>
           <button type="submit">保存核对留痕</button></form>'''
    return html
