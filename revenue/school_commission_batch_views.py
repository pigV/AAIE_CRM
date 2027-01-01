"""Desktop screen for source files, bank rows and separate confirmation steps."""

from html import escape
from urllib.parse import urlencode

from revenue.money import aud_cents
from revenue.school_commission_batch import BANK_COLUMNS, REMIT_COLUMNS, ROOT
from revenue.school_commission_settlement import ROOT as SETTLEMENT_ROOT


def href(uid, **query):
    return ROOT + "?" + urlencode({"batch": uid, **query})


def _attr(value):
    return escape(str(value or ""), quote=True)


def _amount(value):
    return f"A${value / 100:,.2f}"


def _hidden(name, value):
    return f'<input type="hidden" name="{name}" value="{_attr(value)}">'


def _review_form(batch, line, csrf, token, action, field, value, label):
    fields = "".join(_hidden(k, v) for k, v in {
        "csrf": csrf, "operation": action, "line": line,
        "idempotency_key": token, field: value,
    }.items())
    caption = "我已核对原始凭证和分配金额" if action == "confirm" else "我确认将这笔实际到账入账"
    return (f'<form method="post" action="{_attr(href(batch))}">{fields}'
            f'<label><input type="checkbox" name="reviewed" value="1" required> {caption}</label> '
            f'<button type="submit">{label}</button></form>')


def _bank_row(uid, view, csrf, token):
    record, state = view["bank"], view["state"] or {}
    amounts = []
    controls = ""
    if state.get("receipt"):
        status = "已入账"
        target = SETTLEMENT_ROOT + "?" + urlencode({"kind": state["kind"], "target": state["target"]})
        controls = (f'<p><a href="{_attr(target)}">查看收款记录</a> '
                    f'<code>{_attr(state["receipt"])}</code></p>')
        lines = state["lines"]
    elif view["issues"]:
        status = "待核对"
        lines = state.get("lines", [])
        if state:
            controls = '<p>凭证或余额已变更，先核对当前记录。</p>'
    else:
        lines = view["lines"]
        current = state.get("revision") == view["revision"]
        status = "匹配已确认 · 待入账" if current else "待确认匹配"
        if current:
            controls = _review_form(uid, record["line"], csrf, token, "post", "match_uid",
                                    state["match_uid"], "确认入账与分配")
        else:
            controls = _review_form(uid, record["line"], csrf, token, "confirm", "revision",
                                    view["revision"], "确认匹配")
    active = state if state.get("receipt") else view
    if active.get("short"):
        amounts.append(f'应收差额 {_amount(active["short"])}')
    if active.get("remaining"):
        amounts.append(f'待分配余额 {_amount(active["remaining"])}')
    notes = "".join(f'<li>{escape(issue)}</li>' for issue in view["issues"])
    entries = "".join(f'<li>{_attr(line["number"])} · {_attr(line["description"])} · '
                      f'{_amount(line["amount"])} · 结算单第 {line["remit_line"]} 行</li>' for line in lines)
    facts = " · ".join(_attr(record[k]) for k in ("date", "currency", "amount", "payer") if record[k])
    return (f'<section class="panel"><h3>银行第 {record["line"]} 行 · {_attr(record["transaction_id"])}'
            f' · {status}</h3><p>{_attr(record["account"])} · {facts}</p>'
            f'{("<ul>" + notes + "</ul>") if notes else ""}'
            f'{("<ul>" + entries + "</ul>") if entries else ""}'
            f'{("<p>" + " · ".join(amounts) + "</p>") if amounts else ""}{controls}</section>')


def render(service, uid, csrf, new_token, error=""):
    error_html = f'<p role="alert" class="error">{escape(error)}</p>' if error else ""
    heading = ('<p><a href="/revenue/reconciliation?school=1">返回学校佣金对账与异常</a></p>'
               '<h1>学校佣金银行流水和结算单批量对账</h1>')
    if uid:
        source, rows, orphan = service.status(uid)
        originals = "".join(f'<a href="{_attr(href(uid, original=key))}">{label}</a> '
                            for key, field, label in (("bank", "bank_doc", "银行 CSV 原件"),
                                                      ("remittance", "remit_doc", "结算单 CSV 原件"),
                                                      ("attachment", "attachment_doc", "结算 PDF 原件"))
                            if source.get(field))
        unmatched = (f'<p>未找到银行流水的结算单行号 · {", ".join(map(str, orphan))}</p>' if orphan else "")
        only_aud = [view["bank"] for view in rows if view["bank"]["currency"] == "AUD"]
        total = 0
        for row in only_aud:
            try:
                total += aud_cents(row["amount"])
            except ValueError:
                continue
        return (heading + error_html + f'<p><a href="{ROOT}">返回导入和批次</a></p>'
                f'<p>{_attr(source["filename"])} · {len(rows)} 条银行记录 · 有效正数 AUD 原件行合计 {_amount(total)}</p>'
                + f'<p>{originals}</p>' + unmatched
                + "".join(_bank_row(uid, view, csrf, new_token()) for view in rows))
    previous = "".join(f'<li><a href="{_attr(href(item["uid"]))}">{_attr(item["filename"])}</a> '
                       f'· {item["count"]} 条 · {_attr(item["at"])}</li>' for item in service.imports())
    templates = (f'<a href="{ROOT}?template=bank" download>下载银行 CSV 模板</a> · '
                 f'<a href="{ROOT}?template=remittance" download>下载结算 CSV 模板</a>')
    return (heading + error_html + f'<p>{templates}</p>'
            '<p>CSV 使用 UTF-8。银行流水和结算明细使用相同的账户标识及银行交易流水号。'
            '发票以单号匹配。维州请先通过原 RCTI 入口确认学生明细，再填写对应单号、学生标识、课程项和期次。</p>'
            f'<form method="post" enctype="multipart/form-data" action="{ROOT}">'
            + _hidden("operation", "upload") + _hidden("csrf", csrf)
            + '<p><label>银行流水 CSV <input type="file" name="bank" accept=".csv" required></label></p>'
            '<p><label>结算明细 CSV <input type="file" name="remittance" accept=".csv"></label></p>'
            '<p><label>结算单 PDF 原件 <input type="file" name="attachment" accept=".pdf"></label></p>'
            '<button type="submit">上传并预览</button></form>'
            '<h2>已导入批次</h2>' + (f'<ul>{previous}</ul>' if previous else '<p>暂无批次。</p>'))


def template(name):
    columns = {"bank": BANK_COLUMNS, "remittance": REMIT_COLUMNS}.get(name)
    if columns is None:
        raise LookupError("找不到指定模板。")
    return (",".join(columns) + "\r\n").encode("utf-8-sig")
