"""HTML for fixed reports and their matching record drill-downs."""

from calendar import monthrange
from datetime import date
from html import escape
from urllib.parse import urlencode, urlsplit

from business_reporting import (
    AS_OF_METRICS, BUSINESS_METRICS, MONEY, PERIOD_METRICS, REPORTS, SCHOOL_FILTERS, STAGES, STAGE_FILTERS,
    claim_by_school, filters_for_metric, monthly_range, monthly_trend, normalize_school, report_rows, row_stages,
    summarize, trend_metrics, trend_years,
)
from dashboard_business_time import business_date_iso


_PAGE_SIZE = 50


def _html(value):
    return escape(str(value if value is not None else ""), quote=True)


def _url(params):
    return _html("/reports?" + urlencode(params))


def _source(value):
    value = str(value or "")
    try:
        parsed = urlsplit(value)
    except ValueError:
        return ""
    if not value.startswith("/") or value.startswith("//") or parsed.netloc or parsed.scheme:
        return ""
    if "\\" in value or any(ord(char) < 32 for char in value):
        return ""
    return value


def _option(value, label, selected=None):
    flag = " selected" if value == selected else ""
    return f'<option value="{_html(value)}"{flag}>{_html(label)}</option>'


def _hidden(key, value):
    return f'<input type="hidden" name="{_html(key)}" value="{_html(value)}">'


def _money(currency, cents):
    if cents is None:
        return "—"
    major, minor = divmod(abs(cents), 100)
    sign = "-" if cents < 0 else ""
    return f"{_html(currency)} {sign}{major:,}.{minor:02d}"


def _display_total(total, metric):
    if metric in MONEY:
        return " · ".join(_money(currency, cents) for currency, cents in sorted(total.items())) or "0"
    return f"{total:,} {'宗' if metric == 'guardian' else '人'}"


def _nav(filters, allowed_metrics):
    links = []
    period_view = filters.metric != "commission_available" and (
        filters.metric != "trend" or filters.trend_mode == "range"
    )
    for metric in allowed_metrics:
        params = {"metric": metric}
        if metric == filters.metric == "trend":
            params.update(filters.parameters())
        if period_view and metric not in {"trend", "commission_available"}:
            params.update(end=filters.end.isoformat())
            if filters.as_of and metric in AS_OF_METRICS:
                params["as_of"] = "1"
            elif not filters.as_of:
                params.update(start=filters.start.isoformat())
        if filters.stage and metric in STAGE_FILTERS | {"overview", "trend"}:
            params["stage"] = filters.stage
        if filters.school and metric in SCHOOL_FILTERS | {"overview", "trend"}:
            params["school"] = filters.school
        if filters.currency and metric in MONEY:
            params["currency"] = filters.currency
        current = ' aria-current="page"' if metric == filters.metric else ""
        links.append(f'<a href="{_url(params)}"{current}>{_html(REPORTS[metric][0])}</a>')
    return '<nav class="br-nav" aria-label="报表类型">' + "".join(links) + "</nav>"


def _filter_form(filters, rows, allowed_metrics, today, school_options):
    fields = [_hidden("metric", filters.metric)]
    if filters.metric == "commission_available":
        if today:
            fields.append(f"<p>资格查询日 {_html(today)}</p>")
    elif filters.metric == "trend":
        months = "".join(_option(i, f"{i} 月", filters.cutoff) for i in range(1, 13))
        charts = _option("", "签约与下签总览", filters.chart_metric) + "".join(
            _option(metric, REPORTS[metric][0], filters.chart_metric)
            for metric in PERIOD_METRICS if metric in allowed_metrics
        )
        modes = (_option("yoy", "两年同比", filters.trend_mode)
                 + _option("monthly", "单年按月", filters.trend_mode)
                 + _option("range", "指定区间按月", filters.trend_mode))
        fields.extend((
            f'<label>图表指标<select name="chart_metric">{charts}</select></label>',
            f'<label>比较方式<select name="trend_mode">{modes}</select></label>',
        ))
        if filters.trend_mode == "yoy":
            fields.append(_hidden("chart_style", filters.chart_style))
        if filters.trend_mode == "range":
            if filters.as_of:
                fields.append(_hidden("as_of", "1"))
            else:
                fields.append(f'<label>开始日期<input name="start" value="{filters.start}" type="date"></label>')
            fields.append(f'<label>结束日期<input name="end" value="{filters.end}" type="date"></label>')
        else:
            fields.extend((
                f'<label>同比基准年<input name="year1" type="number" min="1" max="9999" value="{filters.year1}" required></label>',
                f'<label>统计年份<input name="year2" type="number" min="1" max="9999" value="{filters.year2}" required></label>',
                f'<label>累计截止月<select name="cutoff">{months}</select></label>',
            ))
    else:
        fields.extend((
            f'<label>开始日期<input name="start" value="{filters.start}" type="date"></label>',
            f'<label>结束日期<input name="end" value="{filters.end}" type="date"></label>',
        ))
        if filters.metric in AS_OF_METRICS:
            flag = " checked" if filters.as_of else ""
            fields.append(f'<label class="br-check"><input type="checkbox" name="as_of" value="1"{flag}>截至结束日累计</label>')
    if filters.metric in SCHOOL_FILTERS | {"overview", "trend"}:
        options = dict(school_options or ())
        options.update((normalize_school(row.get("school_key") or row["school"]), row["school"])
                       for row in rows if row.get("school"))
        if filters.school and filters.school not in options:
            options[filters.school] = filters.school
        schools = _option("", "全部学校", filters.school) + "".join(
            _option(key, label, filters.school)
            for key, label in sorted(options.items(), key=lambda item: str(item[1]).casefold())
        )
        fields.append(f'<label>学校<select name="school">{schools}</select></label>')
    if filters.metric in STAGE_FILTERS | {"overview", "trend"}:
        stages = _option("", "全部学段", filters.stage) + "".join(
            _option(value, label, filters.stage) for value, label in STAGES.items()
        )
        fields.append(f'<label>学段<select name="stage">{stages}</select></label>')
    if filters.metric in MONEY or filters.chart_metric in MONEY:
        currencies = {str(row["currency"]).upper() for row in rows if row.get("currency")}
        if filters.currency:
            currencies.add(filters.currency)
        if currencies:
            options = _option("", "全部币种", filters.currency) + "".join(
                _option(currency, currency, filters.currency) for currency in sorted(currencies)
            )
            fields.append(f'<label>币种<select name="currency">{options}</select></label>')
    return '<form class="br-filter" method="get" action="/reports">' + "".join(fields) + '<button>查询</button></form>'


def _saved_filters(filters, saved, allowed_metrics, csrf):
    links = []
    for item in saved:
        params = item["params"]
        metric = params.get("metric")
        if not isinstance(metric, str) or metric not in allowed_metrics:
            continue
        link = f'<a href="{_url(params)}">{_html(item["name"])}</a>'
        remove = (f'<form method="post" action="/reports/preferences">{_hidden("csrf", csrf)}'
                  f'{_hidden("action", "remove")}{_hidden("name", item["name"])}'
                  f'<button type="submit" class="secondary" aria-label="移除 {_html(item["name"])}">移除</button></form>')
        links.append(f'<li>{link}{remove}</li>')
    inputs = "".join(_hidden(key, value) for key, value in filters.parameters().items())
    return (f'<details class="br-saved"><summary>常用查询</summary><ul>{"".join(links)}</ul>'
            f'<form method="post" action="/reports/preferences">{_hidden("csrf", csrf)}{inputs}'
            '<label>查询名称<input name="name" maxlength="60" required></label>'
            '<button type="submit">保存当前筛选</button></form></details>')


def _report_day(row):
    return business_date_iso(row.get("date")) or ""


def _student_name(student, student_id):
    return (student.get("name") or " ".join(filter(None, (
        student.get("passport_first_name"), student.get("passport_last_name"),
    ))) or student_id or "—")


def _format_amounts(row):
    if "amount_cents" not in row:
        return "—"
    currency = row.get("currency")
    result = [_money(currency, row.get("amount_cents"))]
    for key, label in (("net_cents", "税前"), ("gst_cents", "GST")):
        if row.get(key) is not None:
            result.append(f'{label} {_money(currency, row[key])}')
    received = row.get("received_by_currency") or {}
    if not received and row.get("received_cents") is not None:
        received = {currency: row["received_cents"]}
    result.extend(f"已收 {_money(code, cents)}" for code, cents in sorted(received.items()))
    return "<br>".join(result)


def _detail_table(filters, rows, students, counted):
    params = {**filters.parameters(), "view": filters.view}
    results = sorted(rows, key=lambda row: (_report_day(row), str(row.get("source_id") or "")), reverse=True)
    page_count = max(1, (len(results) + _PAGE_SIZE - 1) // _PAGE_SIZE)
    page_number = min(page_count, filters.page)
    pending = filters.view == "pending"
    counted_rows = {id(row) for row in counted} if pending else set()
    people = len({row["student_id"] for row in rows if row.get("student_id")})
    count_label = f"{people:,} 名学生 · {len(rows):,} 条"
    if pending:
        included_count = sum(id(row) in counted_rows for row in rows)
        count_label += (f"待核实记录 · 已计入 {included_count:,} 条"
                        f" · 未计入 {len(rows) - included_count:,} 条")
    else:
        count_label += "业务记录"
    counts = f'<p class="br-detail-count">{count_label}</p>'
    items = []
    for row in results[(page_number - 1) * _PAGE_SIZE:page_number * _PAGE_SIZE]:
        student_id = str(row.get("student_id") or "")
        student = students.get(student_id, {})
        name = _student_name(student, student_id)
        extra = "<br>" + _html(row["label"]) if row.get("label") else ""
        stage = "、".join(_html(STAGES.get(key, key)) for key in sorted(row_stages(row)))
        href = _source(row.get("href"))
        link = f'<a href="{_html(href)}">查看来源</a>' if href else "—"
        issue = row.get("issue") or ("缺少本次统计所需数据" if pending else "")
        inclusion = ""
        if pending:
            inclusion = ("<td>已计入本次统计</td>" if id(row) in counted_rows
                         else "<td>未计入本次统计</td>")
        money_cell = f"<td>{_format_amounts(row)}</td>" if filters.metric in MONEY else ""
        school = _html(row.get("school") or "—")
        if row.get("payer") and normalize_school(row["payer"]) != normalize_school(row.get("school")):
            school += "<br>付款方 " + _html(row["payer"])
        items.append(
            f'<tr><td>{_html(name)}{extra}</td><td>{_report_day(row) or "待核实"}</td>'
            f'<td>{school}</td><td>{stage or "—"}</td>'
            f'<td>{_html(row.get("status") or "—")}</td>{money_cell}<td>{link}</td>'
            f'<td>{_html(issue)}</td>{inclusion}</tr>'
        )
    if not items:
        return f'<section class="panel">{counts}<p class="empty">此查询没有记录。</p></section>'
    pages = []
    for target, label in ((page_number - 1, "上一页"), (page_number + 1, "下一页")):
        if 1 <= target <= page_count:
            pages.append(f'<a href="{_url(dict(params, page=target))}">{label}</a>')
    pager = f'<div class="br-pager"><span>第 {page_number} / {page_count} 页，共 {len(results)} 条明细</span>{"".join(pages)}</div>'
    amount_header = "<th>金额</th>" if filters.metric in MONEY else ""
    inclusion_header = "<th>是否计入本次统计</th>" if pending else ""
    return (f'<section class="panel">{counts}<div class="table-wrap"><table><thead><tr>'
            f'<th>学生</th><th>业务日期</th><th>学校</th><th>学段</th><th>状态</th>{amount_header}'
            f'<th>来源</th><th>待核实原因</th>{inclusion_header}</tr></thead><tbody>{"".join(items)}</tbody>'
            f'</table></div>{pager}</section>')


def _unapplied_filters(filters, scoped):
    notes = []
    if filters.school and not scoped.school:
        notes.append("全部案件" if scoped.metric.startswith("guardian") else "全体学生")
    if filters.stage and not scoped.stage:
        notes.append("全部学段")
    return notes


def _overview(filters, rows, allowed_metrics, today):
    cards = []
    for metric in BUSINESS_METRICS:
        if metric not in allowed_metrics:
            continue
        scoped = filters_for_metric(filters, metric)
        counted, pending = report_rows(rows, scoped)
        amount = _display_total(summarize(counted, metric), metric)
        params = scoped.parameters()
        context = _unapplied_filters(filters, scoped)
        if metric == "commission_available" and today:
            context.insert(0, f"资格查询日 {today}")
        extra = f'<p class="br-context">{_html(" · ".join(context))}</p>' if context else ""
        cards.append(
            f'<article class="panel br-overview-card"><h3>{_html(REPORTS[metric][0])}</h3>'
            f'<p>{_html(REPORTS[metric][1])}</p>{extra}'
            f'<a class="br-total" href="{_url(dict(params, view="records"))}">{amount}'
            '<small>查看统计明细</small></a>'
            + (f'<a class="br-gap" href="{_url(dict(params, view="pending"))}">待核实 {len(pending)} 条</a>'
               if pending else "")
            + '</article>'
        )
    return ('<section class="br-overview"><h2>综合总览</h2>'
            f'<p>{filters.start} 至 {filters.end}</p><div class="br-overview-grid">{"".join(cards)}</div></section>')


def _bar(value, maximum, number, params, label, slot=1):
    fill = f"{100 * abs(number) / maximum:.2f}%"
    return (f'<a class="br-bar br-series-{slot}" href="{_url(params)}" aria-label="{_html(label)}">'
            f'<span class="br-fill" style="--value:{fill}"></span><strong>{value}</strong></a>')


def _comparison_plot(months, style, unit, currency):
    numbers = [number for group in months for number, *_ in group]
    lower, upper = min(0, min(numbers)), max(1, max(numbers))
    interval = max(1, (upper - lower + 3) // 4)
    magnitude = 10 ** (len(str(interval)) - 1)
    step = next(magnitude * size for size in (1, 2, 5, 10) if magnitude * size >= interval)
    bottom, top = lower // step * step, -(-upper // step) * step
    span = top - bottom
    zero = 100 * top / span
    guides, ticks, labels, marks = [], [], [], []
    lines = [[], []]
    column = 100 / len(months)

    for tick in range(bottom, top + 1, step):
        height = 100 * (top - tick) / span
        guide_class = ' br-yoy-zero' if tick == 0 else ''
        guides.append(f'<span class="br-yoy-guide{guide_class}" style="top:{height:.4f}%"></span>')
        label = _money(currency, tick) if currency else f"{tick:,}"
        ticks.append(f'<span style="top:{height:.4f}%">{label}</span>')

    for index, group in enumerate(months):
        center = column * (index + 0.5)
        labels.append(f'<span>{index + 1} 月</span>')
        close_points = len(group) == 2 and abs(group[0][0] - group[1][0]) * 220 < 26 * span
        for slot, (number, params, label, value) in enumerate(group):
            y = 100 * (top - number) / span
            offset = (slot - 0.5) * column
            if style == "line":
                # Separate coincident targets within the same month.
                x = center + (0.48 * offset if close_points else 0)
                lines[slot].append(f"{10 * x:.3f},{10 * y:.3f}")
                mark_class = "br-yoy-point"
                position = f"left:{x:.4f}%;top:{y:.4f}%;width:{column * 0.45:.4f}%"
            else:
                x = center + 0.46 * offset
                mark_class = "br-yoy-bar"
                position = (f"left:{x:.4f}%;top:{min(y, zero):.4f}%;"
                            f"height:{abs(y - zero):.4f}%;width:{column * 0.27:.4f}%")
            marks.append(
                f'<a class="{mark_class} br-series-{slot + 1}" style="{position}" '
                f'href="{_url(params)}" aria-label="{_html(label)}" title="{_html(label)}">'
                f'<span class="br-yoy-value" aria-hidden="true">{value}</span></a>'
            )

    paths = ""
    if style == "line":
        polylines = "".join(f'<polyline class="br-series-{slot}" points="{" ".join(points)}" '
                            'vector-effect="non-scaling-stroke"/>'
                            for slot, points in enumerate(lines, start=1) if len(points) > 1)
        paths = ('<svg class="br-yoy-lines" viewBox="0 0 1000 1000" preserveAspectRatio="none" '
                 f'aria-hidden="true" focusable="false">{polylines}</svg>')
    return (
        '<div class="br-yoy-scroll" role="region" aria-label="月度对比图" tabindex="0">'
        '<div class="br-yoy-grid">'
        f'<span class="br-yoy-unit">{_html(unit)}</span>'
        '<div class="br-yoy-ticks" aria-hidden="true">' + "".join(ticks) + '</div>'
        '<div class="br-yoy-plot">' + "".join(guides) + paths + "".join(marks) + '</div>'
        f'<div class="br-yoy-months" style="--months:{len(months)}" aria-hidden="true">'
        + "".join(labels) + '</div></div></div>'
    )


def _series_chart(filters, metric, results, years, currency=""):
    scoped = filters_for_metric(filters, metric)
    base = {key: value for key, value in scoped.parameters().items() if key not in {"start", "end"}}
    base["view"] = "records"
    if currency:
        base["currency"] = currency
    series = [results[(metric, year)] for year in years]
    months = [values["months"] for values in series]
    if currency:
        months = [[totals.get(currency, 0) for totals in values] for values in months]
    maximum = max(1, *(abs(value) for values in months for value in values))
    chart_months = []
    totals = []
    unit = "宗" if metric == "guardian" else "人"
    for month in range(1, filters.cutoff + 1):
        group = []
        for year, values in zip(years, months):
            count = values[month - 1]
            start = date(year, month, 1)
            end = date(year, month, monthrange(year, month)[1])
            value = _money(currency, count) if currency else f"{count:,}"
            label = value if currency else f"{value}{unit}"
            group.append((count, dict(base, start=start, end=end), f"{year}年{month}月 {label}", value))
        chart_months.append(group)
    for slot, (year, values) in enumerate(zip(years, series), start=1):
        start = date(year, 1, 1)
        end = date(year, filters.cutoff, monthrange(year, filters.cutoff)[1])
        link = _url(dict(base, start=start, end=end))
        amount = (_money(currency, values["total"].get(currency, 0)) if currency
                  else _display_total(values["total"], metric))
        gap = ""
        if values["pending"] and not currency:
            link_pending = _url(dict(base, start=start, end=end, view="pending"))
            gap = f' <a class="br-gap" href="{link_pending}">待核实 {values["pending"]} 条</a>'
        totals.append(f'<span class="br-series-{slot}"><i></i>{year} 年累计 '
                      f'<a href="{link}"><strong>{amount}</strong></a>{gap}</span>')
    suffix = f"（{_html(currency)}）" if currency else ""
    notes = _unapplied_filters(filters, scoped)
    context = f'<p class="br-context">{_html(" · ".join(notes))}</p>' if notes else ""
    if filters.trend_mode == "yoy":
        if len(series) == 2:
            values = [item["total"].get(currency, 0) if currency else item["total"] for item in series]
            difference = values[1] - values[0]
            amount = (("+" if difference > 0 else "") + _money(currency, difference) if currency
                      else f"{difference:+,} {unit}" if difference else f"0 {unit}")
            totals.append(f'<span class="br-yoy-difference"><strong>同期差额 {amount}</strong></span>')
        graph = _comparison_plot(chart_months, filters.chart_style, currency or unit, currency)
    else:
        rows = []
        for month, group in enumerate(chart_months, start=1):
            bars = "".join(_bar(value, maximum, number, params, label, slot)
                           for slot, (number, params, label, value) in enumerate(group, start=1))
            rows.append(f'<li><span>{month} 月</span>{bars}</li>')
        graph = f'<ol class="br-months-{len(years)}">{"".join(rows)}</ol>'
    return (f'<section class="panel br-chart"><h2>{_html(REPORTS[metric][0])}{suffix}</h2>{context}'
            f'<div class="br-chart-key">{"".join(totals)}</div>{graph}</section>')


def _range_charts(filters, rows, metric):
    scoped = filters_for_metric(filters, metric)
    months, total, pending = monthly_range(rows, filters, metric)
    params = scoped.parameters()
    base = {key: value for key, value in params.items() if key not in {"start", "end", "as_of"}}
    scope = _unapplied_filters(filters, scoped)
    context = f'<p class="br-context">{_html(" · ".join(scope))}</p>' if scope else ""
    charts = []
    period = (f"截至 {scoped.end} 累计" if scoped.as_of
              else f"{scoped.start} 至 {scoped.end} 合计")
    currencies = (sorted(total) or [filters.currency or ""]) if metric in MONEY else [""]
    for currency in currencies:
        values = [counts.get(currency, 0) if metric in MONEY else counts for _, _, counts in months]
        maximum = max(1, *(abs(value) for value in values))
        lines = []
        for (start, end, _), number in zip(months, values):
            display = _money(currency, number) if currency else (
                "0" if metric in MONEY else _display_total(number, metric)
            )
            point = {**base, "start": start, "end": end, "view": "records"}
            if currency:
                point["currency"] = currency
            label = f"{start:%Y-%m}"
            bar = _bar(display, maximum, number, point, f"{label} {display}")
            lines.append(f'<li><span>{label}</span>{bar}</li>')
        cumulative = _money(currency, total.get(currency, 0)) if currency else _display_total(total, metric)
        link = _url(dict(params, view="records", **({"currency": currency} if currency and "currency" not in params else {})))
        suffix = f"（{_html(currency)}）" if currency else ""
        charts.append(
            f'<section class="panel br-chart"><h2>{_html(REPORTS[metric][0])}{suffix}</h2>{context}'
            f'<div class="br-chart-key">{period} '
            f'<a href="{link}">{cumulative}</a></div><ol class="br-range-months">{"".join(lines)}</ol></section>'
        )
    if pending:
        charts.append(f'<p><a href="{_url(dict(params, view="pending"))}">待核实 {pending} 条</a></p>')
    return charts


def _trend(filters, rows, allowed_metrics):
    metrics = trend_metrics(filters, allowed_metrics)
    if filters.trend_mode == "range":
        return '<div class="br-charts">' + "".join(
            chart for metric in metrics for chart in _range_charts(filters, rows, metric)
        ) + "</div>"
    years = trend_years(filters)
    results = monthly_trend(rows, filters, metrics)
    charts = []
    for metric in metrics:
        if metric not in MONEY:
            charts.append(_series_chart(filters, metric, results, years))
            continue
        currencies = sorted({currency for year in years for currency in results[(metric, year)]["total"]})
        for currency in currencies:
            charts.append(_series_chart(filters, metric, results, years, currency))
        if not currencies:
            charts.append('<section class="panel br-chart"><p>所选区间没有可图示的金额。</p></section>')
        for year in years:
            pending = results[(metric, year)]["pending"]
            if pending:
                scoped = filters_for_metric(filters, metric, start=date(year, 1, 1),
                                            end=date(year, filters.cutoff, monthrange(year, filters.cutoff)[1]))
                link = _url(dict(scoped.parameters(), view="pending"))
                charts.append(f'<p><a href="{link}">{year} 年待核实 {pending} 条</a></p>')
    if filters.trend_mode == "yoy":
        buttons = []
        for style, label in (("bar", "并排柱状图"), ("line", "折线图")):
            selection = ' aria-current="true"' if style == filters.chart_style else ''
            link = _url(dict(filters.parameters(), chart_style=style))
            buttons.append(f'<a href="{link}"{selection}>{label}</a>')
        toolbar = ('<nav class="br-chart-style" aria-label="同比图形样式">'
                   + "".join(buttons) + "</nav>")
        return toolbar + '<div class="br-charts br-charts-yoy">' + "".join(charts) + "</div>"
    return '<div class="br-charts">' + "".join(charts) + "</div>"


def _claim_chart(filters, counted):
    groups = claim_by_school(counted)
    currencies = sorted({currency for _, totals in groups.values() for currency in totals})
    if not currencies:
        return '<section class="panel br-chart"><h2>按学校看当前可 CLAIM</h2><p>暂无可比较金额。</p></section>'
    panels = []
    for currency in currencies:
        school_amounts = [(key, name, amounts[currency]) for key, (name, amounts) in groups.items()
                          if currency in amounts]
        maximum = max(1, *(abs(amount) for _, _, amount in school_amounts))
        items = []
        for key, name, amount in sorted(school_amounts, key=lambda item: (-item[2], item[0])):
            value = _money(currency, amount)
            params = dict(filters.parameters(), school=key, currency=currency, view="records")
            bar = (_bar(value, maximum, amount, params, f"{name} {currency} {amount / 100:,.2f}")
                   if key else f"<strong>{value}</strong>")
            items.append(f'<li><span>{_html(name or "学校待核实")}</span>{bar}</li>')
        panels.append(f'<section class="panel br-chart"><h2>按学校看当前可 CLAIM（{_html(currency)}）</h2>'
                      f'<ol class="br-schools">{"".join(items)}</ol></section>')
    return '<div class="br-charts">' + "".join(panels) + "</div>"


def render_report(filters, rows, students, allowed_metrics, saved, csrf, *, today=None, school_options=None):
    metric = filters.metric
    title, description = REPORTS[metric]
    prefix = ('<link rel="stylesheet" href="/assets/business-reporting.css">'
              '<section class="br-report" aria-label="数据报表">'
              f'{_nav(filters, allowed_metrics)}<section class="panel br-top">'
              f'{_filter_form(filters, rows, allowed_metrics, today, school_options)}'
              f'{_saved_filters(filters, saved, allowed_metrics, csrf)}</section>')
    if metric == "overview":
        return prefix + _overview(filters, rows, allowed_metrics, today) + "</section>"
    if metric == "trend":
        return prefix + _trend(filters, rows, allowed_metrics) + "</section>"
    counted, pending = report_rows(rows, filters)
    total = _display_total(summarize(counted, metric), metric)
    params = filters.parameters()
    summary = (f'<section class="panel br-summary"><div><h2>{_html(title)}</h2>'
               f'<p>{_html(description)}</p></div><div class="br-summary-values">'
               f'<a class="br-total" href="{_url(dict(params, view="records"))}">{total}'
               f'<small>查看统计明细</small></a>')
    if pending:
        summary += f'<a class="br-gap" href="{_url(dict(params, view="pending"))}">待核实 {len(pending)} 条</a>'
    summary += "</div></section>"
    if metric in PERIOD_METRICS and "trend" in allowed_metrics:
        chart_params = {"metric": "trend", "chart_metric": metric, "trend_mode": "range",
                        "start": filters.start, "end": filters.end,
                        "school": filters.school, "stage": filters.stage, "currency": filters.currency}
        if filters.as_of:
            chart_params.pop("start")
            chart_params["as_of"] = "1"
        label = "查看截至该日的月度图" if filters.as_of else "查看所选区间的月度图"
        summary += f'<div><a href="{_url(chart_params)}">{label}</a></div>'
    detail = _claim_chart(filters, counted) if metric == "commission_available" and filters.view == "summary" else ""
    if filters.view != "summary":
        source = counted if filters.view == "records" else pending
        title = "统计明细" if filters.view == "records" else "待核实"
        detail = f'<h2 class="br-detail-title">{title}</h2>' + _detail_table(filters, source, students, counted)
    return prefix + summary + detail + "</section>"
