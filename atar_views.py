"""Read-only school and report views use frozen confirmed data only."""
from collections import defaultdict, Counter
from html import escape
import json
from urllib.parse import urlsplit, urlencode
from atar_results import LABELS, SCOPES, available


def esc(v):
    return escape(str(v), quote=True)


def link(url, text):
    try:
        p = urlsplit(url)
        if p.scheme=='https' and p.hostname and not p.username and not p.password:
            return f'<a href="{esc(url)}" target="_blank" rel="noopener noreferrer">{esc(text)}</a>'
    except ValueError:
        pass
    return esc(text)


def grouped(rows):
    data = defaultdict(dict)
    for row in rows:
        if row['metric'] in LABELS:
            data[row['year'],row['scope']][row['metric']] = row
    return data


def display(key, value):
    if key.endswith('%') or key=='participation':
        return value+'%'
    if key.endswith('人') or key in ('perfect','cohort','recipients'):
        return value+' 人'
    return value


def panel(rows):
    if not rows:
        return ''
    lines = []
    for (year,scope), metrics in grouped(rows).items():
        urls = list(dict.fromkeys(r['source_url'] for r in metrics.values()))
        cells = []
        for k,label in LABELS.items():
            if k not in metrics:
                continue
            r = metrics[k]
            ref = f"<sup>{urls.index(r['source_url'])+1}</sup>" if len(urls)>1 else ''
            cells.append(f'<span style="display:inline-block;margin:2px 12px 2px 0">{esc(label)} <b>{esc(display(k,r["value"]))}</b>{ref}</span>')
        sources = ' · '.join(link(u, '校方公告'+(str(i+1) if len(urls)>1 else '')) for i,u in enumerate(urls))
        lines.append(f'<div style="break-inside:avoid;padding:6px 0;border-top:1px solid #cbd5e1"><b>{esc(year)} · {esc(scope)}</b>　{sources}<br>{"".join(cells)}</div>')
    return '<div class="panel atar-summary"><h3>ATAR · 校方公布</h3>'+''.join(lines)+'</div>'


def comparison(schools):
    if not any(s.get('atar') for s in schools):
        return ''
    result = []
    latest = max(r['year'] for s in schools for r in s.get('atar',[]))
    for s in schools:
        data = grouped(s.get('atar',[]))
        matches = [(scope,metrics) for (y,scope),metrics in data.items() if y==latest]
        for scope,metrics in matches or [('—',{})]:
            values = []
            for key in ('median','≥99%','≥95%','≥90%','≥80%'):
                r = metrics.get(key)
                values.append('<td>'+(link(r['source_url'],display(key,r['value'])) if r else '—')+'</td>')
            school_name = s.get('basic_info',{}).get('school_name','')
            result.append(f'<tr><td>{esc(school_name)}</td><td>{esc(scope)}</td>{"".join(values)}</tr>')
    return f"""<div class="panel atar-comparison"><h3>{esc(latest)} ATAR 对比 · 校方公布</h3>
      <p>仅列同届已核实指标。请按相同课程和分组比较。— 表示缺少同口径数据。</p>
      <div class="table-wrap" style="overflow-x:auto"><table><thead><tr><th>学校</th><th>范围</th><th>中位数</th>
      <th>≥99</th><th>≥95</th><th>≥90</th><th>≥80</th></tr></thead><tbody>{''.join(result)}</tbody></table></div></div>"""


PATH = '/schools/collection/atar'


def dashboard(db, query, csrf, admin):
    if not available(db):
        return '<section class="panel">尚未创建 ATAR 采集批次。</section>'
    def param(key):
        return (query.get(key) or [''])[0]
    checks = db.all("""SELECT a.*,s.school_name FROM atar_checks a JOIN schools s ON s.id=a.school_id
                      WHERE s.deleted_at IS NULL AND s.state='VIC' ORDER BY year DESC,s.school_name""")
    all_rows = db.all("""SELECT * FROM atar_evidence WHERE status IN ('Pending','Confirmed')
                     ORDER BY year DESC,metric,scope,id""")
    by_pair = defaultdict(list)
    for r in all_rows:
        by_pair[r['school_id'],r['year']].append(r)
    totals = Counter()
    items = []
    for c in checks:
        rows = by_pair[c['school_id'],c['year']]
        conflicts = defaultdict(set)
        for r in rows:
            conflicts[r['scope'],r['metric']].add(float(r['value']))
        conflict = any(len(vals)>1 for vals in conflicts.values())
        pending = sum(r['status']=='Pending' for r in rows)
        confirmed = len(rows)-pending
        status = ('冲突' if conflict else '待复核' if pending else '已有确认' if confirmed
                  else '已驳回' if c['status']=='待复核' else c['status'])
        totals[status]+=1
        if (param('school') and str(c['school_id'])!=param('school') or
            param('q').lower() not in c['school_name'].lower() or
            param('year') and str(c['year'])!=param('year') or
            param('status') and status!=param('status')):
            continue
        href = PATH+'?'+urlencode(dict(school=c['school_id'],year=c['year']))
        items.append(f'<tr><td><a href="{esc(href)}">{esc(c["school_name"])}</a></td><td>{c["year"]}</td>'
                     f'<td>{status}</td><td>{pending}</td><td>{confirmed}</td><td>{esc(c["checked"][:10])}</td></tr>')
    filters = ''.join(f'<a class="secondary button-link compact" href="{PATH}?status={esc(k)}">{k} {v}</a>' for k,v in totals.items())
    body = f"""<a class="back-link" href="/schools/collection">← 信息采集中心</a><section class="panel">
    <h2>维州 ATAR · 校方公告核验</h2><p>{len(set(c['school_id'] for c in checks))} 所学校 · {len(checks)} 个学校年度。
    仅管理员逐项核对后进入学校详情与新建报告。暂未定位不代表校方没有公布。</p>
    <div class="row-actions"><a class="secondary button-link" href="{PATH}">全部</a>{filters}</div>
    <form class="filter-bar" method="get" action="{PATH}"><label>学校<input name="q" value="{esc(param('q'))}"></label>
    <label>届别<input name="year" inputmode="numeric" value="{esc(param('year'))}"></label><button>查询</button></form>
    <div class="table-wrap"><table><thead><tr><th>学校 · 点开核对</th><th>届别</th><th>状态</th><th>待核</th><th>已确认</th><th>检查日期</th></tr></thead>
    <tbody>{''.join(items)}</tbody></table></div></section>"""
    for c in checks:
        if (str(c['school_id']),str(c['year']))!=(param('school'),param('year')):
            continue
        rows = by_pair[c['school_id'],c['year']]
        body += panel([r for r in rows if r['status']=='Confirmed'])
        issues = json.loads(c['issues'])
        if issues:
            body += '<details class="panel"><summary>待核材料及访问记录</summary>'+''.join(
                '<p>'+link(url, label+' · '+url[:95])+'</p>' for label,url in issues)+'</details>'
        for r in rows:
            if r['status']!='Pending':
                continue
            body += f"""<article class="panel"><h3>{c['year']} · {esc(LABELS[r['metric']])}　{esc(display(r['metric'],r['value']))}</h3>
              <p>待核范围　{esc(r['scope'])}</p>
              <p>{link(r['source_url'],'查看校方原文')}　发布日期 {esc(r['published'] or '待核')}　{esc(r['flag'])}</p>
              <blockquote>{esc(r['excerpt'])}</blockquote>"""
            if admin:
                body += f"""<form method="post" action="{PATH}" class="stack-form">
                <input type="hidden" name="csrf" value="{esc(csrf)}"><input type="hidden" name="evidence_id" value="{r['id']}">
                <label>核实范围<input name="scope" list="atar-scopes" required placeholder="选择范围或输入 校区 · 校区名称"></label>
                <label>核实依据<input name="reason" required maxlength="300" placeholder="核对届别、课程、人数或比例及原始公告"></label>
                <div class="row-actions"><button name="decision" value="Confirmed">确认本项</button>
                <button name="decision" class="secondary" value="Rejected" formnovalidate>驳回（填写依据）</button>
                <button name="decision" class="danger" value="Replace" onclick="return confirm('替换相同范围及年度的已确认值？')">替换已确认值</button></div></form>"""
            body+='</article>'
    return body+'<datalist id="atar-scopes">'+''.join(f'<option value="{scope}">' for scope in SCOPES)+'</datalist>'
