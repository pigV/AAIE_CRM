"""Grouped VCAA records. Rendering uses only data captured in the report snapshot."""
from html import escape
import json
import re

SOURCE = "VCAA SSCAI"
COMPLETION = "Percentage of satisfactory VCE completions"
METRICS = {"median_score": "Median VCE study score",
           "top_scores_percentage": "Percentage of study scores of 40 and over",
           "result_metric_value": COMPLETION}


def numeric(value, limit=100):
    text = str(value).strip()
    return text if re.fullmatch(r"\d+(?:\.\d+)?", text) and float(text) <= limit else ""


def values(raw):
    return {field: numeric(raw[key], 50 if field == "median_score" else 100)
            for field, key in METRICS.items()}


def catalog(db):
    if not db.all("SELECT 1 FROM sqlite_master WHERE type='table' AND name='school_academic_groups'", ()):
        return {}
    return {r["official_name"]: dict(r) for r in db.all(
        """SELECT g.*,s.school_name FROM school_academic_groups g JOIN schools s ON s.id=g.school_id
           WHERE g.source_name=? AND s.deleted_at IS NULL AND s.state='VIC'""", (SOURCE,))}


def bind_upload(groups, row):
    raw = row["raw"]
    group = groups.get(raw.get("School")) or groups.get(row.get("school_name_raw"))
    if group:
        if raw.get("School") != group["official_name"] or raw.get("Locality") != group["locality"]:
            raise ValueError("VCAA 分组的学校名称或地区与官方记录不符。")
        if not all(key in raw for key in METRICS.values()):
            raise ValueError("缺少 VCAA 原始成绩列。")
        row.update(values(raw), school_name_raw=group["official_name"], rank="", score="",
                   percentile="", result_metric_name=COMPLETION, group_id=group["id"])
    return group


def check_publication(conn, batch, row):
    group_id = row.get("group_id")
    if batch["source_name"] != SOURCE and group_id is None:
        return
    candidates = conn.execute(
        """SELECT * FROM school_academic_groups WHERE source_name=? AND
           (school_id=? OR official_name=? OR id=?)""",
        (SOURCE, row["suggested_school_id"], row["school_name_raw"], group_id)).fetchall()
    if not candidates and group_id is None:
        return
    group = next((g for g in candidates if g["id"] == group_id), None)
    raw = json.loads(row["raw_row_json"] or "{}")
    if (not group or batch["source_name"] != SOURCE or batch["state"] != "VIC"
            or not batch["version_key"] or batch["ranking_system"] != "VCE"
            or row["suggested_school_id"] != group["school_id"]
            or row["school_name_raw"] != group["official_name"] or row["rank"] or row["score"]
            or row["percentile"] or row["data_year"] != batch["data_year"]
            or not isinstance(raw, dict) or raw.get("School") != group["official_name"]
            or raw.get("Locality") != group["locality"] or not all(k in raw for k in METRICS.values())
            or row["result_metric_name"] != COMPLETION
            or any((row[k] or "") != v for k, v in values(raw).items())):
        raise ValueError("VCAA 分组与原始成绩或学校不一致，已取消发布。")
    if conn.execute("""SELECT 1 FROM school_academic_rankings WHERE group_id=? AND data_year=?
                       AND is_latest_verified=1 AND version_number>?""",
                    (group_id, batch["data_year"], batch["version_number"])).fetchone():
        raise ValueError("此分组已有更新版本。")


def published(db, school_id=None):
    """Return school -> year -> ordered groups. Pending imports never enter this query."""
    result = {}
    params = (SOURCE,)
    condition = ""
    if school_id is not None:
        condition = " AND g.school_id=?"
        params += (school_id,)
    for item in db.all(
        """SELECT g.school_id, g.id group_id, g.display_name, g.official_name, g.group_code,
                  g.locality,g.group_type, a.data_year, a.median_score,a.top_scores_percentage,
                  a.result_metric_name,a.result_metric_value,a.source_name,a.source_type,
                  a.source_url,a.review_status,a.imported_at,a.version_key
           FROM school_academic_groups g JOIN school_academic_rankings a
             ON a.group_id=g.id AND a.school_id=g.school_id AND a.source_name=g.source_name
           WHERE g.source_name=? AND a.review_status='Confirmed' AND a.is_latest_verified=1"""
        + condition + " ORDER BY a.data_year DESC,g.display_order,a.version_number DESC,a.id DESC", params):
        r = dict(item)
        groups = result.setdefault(r["school_id"], {}).setdefault(r["data_year"], [])
        if any(g["group_id"] == r["group_id"] for g in groups):
            continue
        for key in METRICS:
            r[key] = numeric(r[key], 50 if key == "median_score" else 100)
        if r["result_metric_name"] != COMPLETION:
            r["result_metric_value"] = ""
        groups.append(r)
    return result


def scoped_ranks(db, school_id=None):
    """Only published third-party groups. Never use their rank as a whole-school value."""
    if not db.all("SELECT 1 FROM sqlite_master WHERE name='school_academic_groups'", ()):
        return {}
    result = {}
    condition = " AND g.school_id=?" if school_id is not None else ""
    for row in db.all(
        """SELECT g.school_id,g.id,g.display_name,g.group_type,a.data_year,a.rank,a.imported_at
           FROM school_academic_groups g JOIN school_academic_rankings a
             ON a.group_id=g.id AND a.school_id=g.school_id AND a.source_name=g.source_name
           WHERE g.source_name='Better Education' AND a.review_status='Confirmed'
             AND a.ranking_system='VCE' AND a.state='VIC' AND a.rank<>''"""
        + condition + " ORDER BY g.display_order,a.version_number DESC,a.id DESC",
        (school_id,) if condition else ()):
        items = result.setdefault(row["school_id"], {}).setdefault(row["data_year"], [])
        if not any(x["id"] == row["id"] for x in items):
            items.append(dict(row))
    return result


def rank_text(row):
    items = row.get("rank_groups", [])
    if items:
        return " · ".join(f"{g['display_name']} #{g['rank']}" for g in items)
    return str(row.get("rank") or "")


def annual_rows(db, school_id, rows, merge):
    if not school_id:
        return merge(rows)
    ranks = scoped_ranks(db, school_id).get(school_id, {})
    if not db.all("SELECT 1 FROM sqlite_master WHERE name='school_academic_groups'", ()):
        return merge(rows)
    official = db.all("SELECT 1 FROM school_academic_groups WHERE school_id=? AND source_name=?",
                      (school_id, SOURCE))
    years = published(db, school_id).get(school_id, {}) if official else {}
    clean = [r for r in rows if not official or r["source_name"] != SOURCE]
    for year, groups in years.items():
        clean.append(dict(data_year=year, source_name=SOURCE, source_type="official_academic_results",
                          source_url=groups[0]["source_url"], review_status="Confirmed",
                          imported_at=max(g["imported_at"] for g in groups)))
    for year, items in ranks.items():
        clean.append(dict(data_year=year, source_name="Better Education", source_type="third_party_ranking",
                          review_status="Confirmed", imported_at=max(g["imported_at"] for g in items)))
    result = merge(clean)
    for r in result:
        groups = years.get(r["data_year"])
        if groups:
            r.update(academic_groups=groups, median_score="", top_scores_percentage="",
                     result_metric_name="", result_metric_value="")
        if r["data_year"] in ranks:
            r.update(rank_groups=ranks[r["data_year"]], rank="")
    return result


def has_groups(rows):
    return any(r.get("academic_groups") for r in rows)


def display(value, suffix=""):
    return str(value) + suffix if numeric(value) else "—"


def summary(row):
    parts = [f"{g['display_name']} {display(g['median_score'])} / {display(g['top_scores_percentage'], '%')} / {display(g['result_metric_value'], '%')}"
             for g in row["academic_groups"]]
    text = f"{SOURCE} {row['data_year']}（VCE 中位分 / 40+ 占比 / 完成率）" + "，".join(parts)
    if row.get("rank_groups"):
        text += " | Better Education 分组排名 " + rank_text(row)
    return text


def coverage(years):
    year = max(years)
    groups = years[year]
    items = "".join(f"<div>{escape(g['display_name'])} · {escape(g['official_name'])} · "
                    f"VCE 中位分 {display(g['median_score'])} · 40+ {display(g['top_scores_percentage'], '%')} · "
                    f"完成率 {display(g['result_metric_value'], '%')}</div>" for g in groups)
    return f"<details><summary>{escape(year)} · {len(groups)} 个官方分组</summary>{items}</details>"


def detail_rows(rows):
    for r in rows:
        if not r.get("academic_groups") or r.get("rank"):
            yield dict(r, rank=rank_text(r)) if r.get("rank_groups") else r
        elif r.get("rank_groups"):
            yield dict(r, rank=rank_text(r), source_name="Better Education",
                       source_type="third_party_ranking", source_url="")
        for g in r.get("academic_groups", []):
            yield dict(g, rank="", percentile="", source_name=f"{SOURCE} · {g['display_name']} · {g['official_name']}")


# Stable category colours in both the comparison and school detail pages.
PALETTE = {"boys": "#2463D3", "girls": "#BE397C", "pangea": "#098375"}
FIELDS = (("median_score", "VCE 中位分", 50, ""),
          ("top_scores_percentage", "40+ 占比", 100, "%"),
          ("result_metric_value", "VCE 完成率", 100, "%"))


def group_colour(group):
    return PALETTE.get(group.get("group_code"), "#6256B8")


def colour_key(group):
    return (f'<span style="display:inline-block;width:9px;height:9px;border-radius:2px;'
            f'background:{group_colour(group)};margin-right:5px"></span>'
            + escape(group['display_name']))


def group_plot(groups, field, title, maximum, suffix):
    """Keep common zero-based axes, including for a single year. Gaps stay gaps."""
    if not any(numeric(g.get(field), maximum) for g in groups):
        return ""
    width = max(240, 54 * len(groups) + 40)
    unit = (width - 36) / len(groups)
    bars = []
    descriptions = []
    for i, g in enumerate(groups):
        value = numeric(g.get(field), maximum)
        label = escape(g["display_name"].replace("Pangea 在线校区", "Pangea"))
        year = escape(str(g["data_year"]))
        colour = group_colour(g)
        centre = round(32 + (i + .5) * unit, 2)
        height = 113 * float(value) / maximum if value else 0
        y = 145 - height
        shown = display(value, suffix)
        descriptions.append(f"{year} {label} {shown}")
        if value:
            bars.append(f'<rect class="vcaa-value-bar" x="{centre-14}" y="{y:.3f}" width="28" '
                        f'height="{height:.3f}" rx="3" fill="{colour}"/>')
        bars.append(f'<text x="{centre}" y="{y-6:.2f}" font-size="13" font-weight="700" fill="{colour}">{shown}</text>'
                    f'<text x="{centre}" y="162" font-size="11" font-weight="600">{label}</text>'
                    f'<text x="{centre}" y="177" font-size="11" fill="#52677D">{year}</text>')
    ticks = []
    for y, v in ((32, maximum), (88.5, maximum/2), (145, 0)):
        ticks.append(f'<path d="M32 {y}H{width-4}" stroke="#D1DFEB" stroke-width="1"/>'
                     f'<text x="26" y="{y+3}" font-size="10" text-anchor="end" fill="#586F85">{v:g}{suffix}</text>')
    desc = escape(title) + " · " + "，".join(descriptions)
    return f"""<div class="vcaa-plot" style="flex:1 1 210px;min-width:0;padding:9px 6px;background:#f6f9fc;border:1px solid #dfe8f1;border-radius:8px;text-align:center;break-inside:avoid">
    <strong style="font-size:14px;color:#16344f">{escape(title)}</strong>
    <svg viewBox="0 0 {width} 185" width="100%" role="img" aria-label="{desc}"
         style="display:block;max-height:220px" text-anchor="middle" fill="#18344d" xmlns="http://www.w3.org/2000/svg">
    <title>{desc}</title>{''.join(ticks)}{''.join(bars)}</svg></div>"""


def grouped_graph(rows):
    groups = [g for row in rows for g in row.get("academic_groups", [])]
    if not groups:
        return ""
    plots = "".join(group_plot(groups, *args) for args in FIELDS)
    if not plots:
        return ""
    return f"""<div class="vcaa-plots" style="display:flex;flex-wrap:wrap;gap:10px;margin:12px 0;break-inside:avoid">{plots}</div>"""


def score_cell(group, field, title, maximum, suffix):
    value = numeric(group.get(field), maximum)
    if not value:
        return "<td>—</td>"
    pct = 100 * float(value) / maximum
    return f"""<td><strong>{value}{suffix}</strong>
    <div style="background:#e4edf5;height:7px;border-radius:4px;margin-top:5px" aria-hidden="true">
    <div style="background:{group_colour(group)};height:7px;width:{pct:.3f}%;border-radius:4px"></div></div></td>"""


def report(rows):
    table = []
    ranks = []
    for row in rows:
        year = escape(str(row["data_year"]))
        if row.get("rank") and "Better Education" in row.get("source_name", ""):
            ranks.append(f"{year} 年第 {escape(str(row['rank']))} 名")
        for g in row.get("academic_groups", []):
            table.append(f"""<tr><td>{year}</td><td><strong>{colour_key(g)}</strong>
            <br>{escape(g['official_name'])}<br><small>{escape(g['locality'].title())}</small></td>
            <td><strong>{display(g['median_score'])}</strong></td>
            <td>{display(g['top_scores_percentage'], '%')}</td><td>{display(g['result_metric_value'], '%')}</td></tr>""")
    better = '<p>Better Education 学校排名 · ' + '，'.join(ranks) + '</p>' if ranks else ""
    for row in rows:
        if row.get("rank_groups"):
            better += (f"<p>Better Education · {escape(str(row['data_year']))} 分组排名 · "
                       f"{escape(rank_text(row))}</p>")
    graph = grouped_graph(rows)
    return f"""<div class="vcaa-group-report">
    <div class="report-advisor-note"><strong>VCAA SSCAI · 分组成绩</strong>
    <p>请按学生就读的组别或校区查看。各组单独统计，未合并计算全校成绩。</p></div>
    {graph}
    <div style="overflow-x:auto"><table style="table-layout:auto"><thead><tr><th>年份</th><th>官方分组</th>
    <th>VCE 中位分</th><th>40+ 占比</th><th>VCE 完成率</th></tr></thead>
    <tbody>{''.join(table)}</tbody></table></div>
    <p class="report-muted">VCE 中位分指各科 Study Score 的中位数，满分 50。40+ 占比指达到 40 分及以上的科目成绩比例。破折号表示未公布或无可用数值。</p>
    {better}</div>"""


def comparison_table(comparison, overview):
    cards = []
    for index, school in enumerate(comparison, 1):
        raw = school.get("raw") or {}
        latest = next(iter(raw.get("rankings") or []), {})
        groups = latest.get("academic_groups", [])
        if not groups and latest.get("source_name") == SOURCE:
            groups = [dict(latest, display_name="全校", official_name=school["name"],
                           locality=school.get("suburb") or "")]
        if groups:
            items = []
            for g in groups:
                items.append(f"""<tr>
                <td style="width:43%"><strong>{colour_key(g)}</strong><br>
                {escape(g['official_name'])} · {escape(g['locality'].title())}</td>
                {''.join(score_cell(g, *args) for args in FIELDS)}</tr>""")
            body = f"""<p class="report-muted">{escape(latest['data_year'])} · VCAA SSCAI</p>
            <div style="overflow-x:auto"><table><thead><tr><th style="width:43%">官方分组</th>
            <th>VCE 中位分</th><th>40+ 占比</th><th>VCE 完成率</th></tr></thead>
            <tbody>{''.join(items)}</tbody></table></div>"""
        else:
            body = f"<p>{escape(overview(raw) or '暂无可用成绩')}</p>"
        if groups and latest.get("rank_groups"):
            body += f"<p>Better Education 分组排名 · {escape(rank_text(latest))}</p>"
        cards.append(f"""<article style="margin:19px 0;break-inside:avoid">
        <h3>{index}. {escape(school['name'])}</h3>{body}</article>""")
    return f"""<div class="vcaa-comparison">
    <div class="report-advisor-note"><strong>学术成绩对比</strong>
    <p>每所学校列出最近一年的成绩。请按就读组别或校区比较，各组数据不代表全校。中位分按 50 分满分显示，两项比例均按 100% 显示。</p></div>
    {''.join(cards)}</div>"""
