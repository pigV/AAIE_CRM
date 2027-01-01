"""Server-rendered views. Never join different sources into one line."""
from collections import defaultdict
from contextlib import closing
from html import escape
from urllib.parse import urlencode
import csv,io,json,sqlite3,math
from .review import academic, gaps
from .registration import registry
from . import snapshot
from .catalog import accessible, international, label
from . import confirmed_median, confirmed_rows, split_confirmed
from . import split_valid,reprocess,STATES,UNITS,connect,enabled,stage,transition,now,ROOT

BASE="/school-rankings"
COLORS=["#315bef","#7557e8","#087f92","#128251","#b33859"]
CSS="""<style>
.sr {
  --sr-blue:#315bef; --sr-ink:#202a3c; --sr-muted:#65738c; --sr-border:#e4e9f2;
  --sr-soft:#f7f9fd; --sr-shadow:0 8px 24px #c9d3e647;
  display:grid; grid-template-columns:minmax(0,1fr); gap:16px; min-width:0;
  color:#465268; font:inherit; font-size:14px; line-height:1.5;
}
.sr * {box-sizing:border-box}
.sr .box,.sr .kpi {min-width:0; margin:0; padding:18px; border:1px solid var(--sr-border);
  border-radius:18px; background:#fff; box-shadow:var(--sr-shadow)}
.sr h2,.sr h3,.sr p {margin:0; color:var(--sr-ink)}
.sr h2 {font-size:23px; line-height:1.35; letter-spacing:-.4px}
.sr h3 {font-size:16px; font-weight:650}
.sr small,.sr .muted {display:block; color:var(--sr-muted); font-size:12px; line-height:1.55}
.sr .sr-head {display:flex; align-items:center; gap:14px; flex-wrap:wrap}
.sr .sr-head>div.bar {margin-left:auto}
.sr .sr-head p {font-size:12px; margin-top:5px; color:var(--sr-muted)}
.sr .sr-title {min-width:0; flex:1 1 260px}
.sr .sr-head .bar:empty {display:none}
.sr .sr-title>small {color:var(--sr-blue); font-size:11px; font-weight:700; letter-spacing:1.1px; text-transform:uppercase}
.sr .bar,.sr .fields,.sr .leg,.sr .sr-actions,.sr .sr-results {display:flex; align-items:center; flex-wrap:wrap; gap:10px}
.sr .bar,.sr .sr-results {justify-content:space-between}
.sr .sr-results h3 small {display:inline; margin-left:10px; font-weight:500}
.sr .sr-results + details {margin-top:8px}
.sr details [hidden] {display:none}
.sr summary {cursor:pointer; font-weight:600; font-size:13px; color:var(--sr-blue)}
.sr .sr-actions {margin-left:auto}
.sr .sr-metrics,.sr .grid {display:grid; gap:14px; grid-template-columns:repeat(4,minmax(0,1fr))}
.sr .kpi {display:grid; grid-template-columns:44px 1fr; align-items:center; column-gap:14px;
  padding:16px 20px; border-radius:16px; font-variant-numeric:tabular-nums}
.sr .sr-icon {color:var(--sr-blue); background:#eaf0ff; border-radius:13px; width:44px; height:44px;
  display:grid; place-items:center; flex:none; grid-row:span 2}
.sr .sr-icon svg {width:22px; height:22px}
.sr .kpi:nth-child(2) .sr-icon {color:#7557e8; background:#f0ecff}
.sr .kpi:nth-child(3) .sr-icon {color:#13865a; background:#e5f8ef}
.sr .kpi:nth-child(4) .sr-icon {color:#af6a05; background:#fff5df}
.sr .kpi b {font-size:27px; line-height:1.2; font-weight:700; color:var(--sr-ink)}
.sr .fields {align-items:end; gap:12px; margin:14px 0 0}
.sr .ranking-filters {display:grid; grid-template-columns:repeat(5,minmax(0,1fr)) minmax(170px,1fr)}
.sr .ranking-filters label:has([name=q]) {grid-column:span 2}
.sr label {display:block; font-size:12px; font-weight:600; color:#465268; flex:1 1 140px; min-width:0; margin:0}
.sr .fields input,.sr .fields select {display:block; width:100%; height:42px; min-width:0; min-height:0;
  padding:8px 11px; margin:5px 0 0; border:1px solid #dce4f3; border-radius:11px; background-color:white;
  box-shadow:none; color:var(--sr-ink); font:inherit; font-weight:450; font-size:14px}
.sr .fields input[type=hidden] {display:none}
.sr input[type=checkbox] {width:17px; height:17px; min-height:0; margin:0; vertical-align:middle; cursor:pointer; accent-color:var(--sr-blue)}
.sr a {color:var(--sr-blue); text-decoration:none; font-weight:600}
.sr a:hover {text-decoration:underline}
.sr .btn,.sr button {display:inline-flex; align-items:center; justify-content:center; gap:7px;
  width:auto; min-height:44px; padding:9px 16px; margin:0; border:1px solid transparent;
  color:#fff; background:linear-gradient(152deg,#315bef 14%,#7557e8 86%); border-radius:14px;
  box-shadow:0 6px 14px #315bef26; cursor:pointer; font-size:14px; line-height:20px; font-weight:600; white-space:nowrap}
.sr button svg {width:17px; height:17px}
.sr .btn:hover,.sr button:hover {filter:brightness(1.06); text-decoration:none}
.sr .btn.light {background:#fff; border-color:#dce4f3; color:#465268; box-shadow:none}
.sr .btn.light:hover {background:#eaf0ff; color:var(--sr-blue); filter:none}
.sr :is(a,button,input,select,summary,.scroll):focus-visible {outline:3px solid #9ab2ff; outline-offset:2px}
.sr .ranking-filters .sr-actions {justify-content:flex-end; flex-wrap:nowrap; margin:0}
.sr .sr-note {margin-top:12px; display:flex; gap:7px; align-items:flex-start; font-size:12px; color:var(--sr-muted)}
.sr .sr-note svg {flex:none; width:16px; height:16px; color:#6077ae}
.sr .warn {background:#fff5de; color:#85530e; border-radius:12px; padding:10px 15px}
.sr .scroll {overflow:auto; max-width:100%; margin:14px 0; border-radius:11px; scrollbar-color:#c7d2e8 transparent}
.sr .scroll table {width:max-content; min-width:100%; table-layout:auto; border-collapse:collapse; white-space:nowrap;
  font-size:13px; font-variant-numeric:tabular-nums; margin:0}
.sr .scroll table td,.sr .scroll table th {max-width:none; white-space:nowrap; word-break:normal;
  overflow-wrap:normal; padding:13px 11px; border:0; border-bottom:1px solid #eef2f8; vertical-align:middle; text-align:left; color:#465268}
.sr .scroll table th {font-size:12px; background:var(--sr-soft); color:#60708d; border:none; font-weight:600; padding-block:11px}
.sr .scroll th:first-child {border-radius:10px 0 0 10px}
.sr .scroll th:last-child {border-radius:0 10px 10px 0}
.sr .scroll tr:hover td {background:#f6f9ff}
.sr .scroll tr:has(:checked) td {background:#eef3ff}
.sr td a,.sr td b {font-size:14px}
.sr .scroll td small {margin-top:2px; font-size:12px}
.sr .scroll .sr-school {display:block; white-space:normal; overflow-wrap:anywhere; width:clamp(195px,19vw,330px)}
.sr .scroll .sr-school small {white-space:normal; overflow-wrap:anywhere}
.sr .rank {font-size:18px; color:var(--sr-blue)}
.sr .up {color:#08754a}
.sr .down {color:#c63042}
.sr .pill {display:inline-flex; align-items:center; border-radius:999px; background:#f0f3f9; color:#596782; padding:3px 9px; font-size:12px; font-weight:500}
.sr .pill.ok {color:#08754a; background:#e5f8ef}
.sr .sr-pages {justify-content:center; font-size:13px; color:var(--sr-muted); gap:20px}
.sr .sr-pages .btn {min-height:36px; border-radius:10px; font-size:13px; padding:6px 14px}
.sr .grid {grid-template-columns:repeat(auto-fit,minmax(min(400px,100%),1fr))}
.sr .grid svg {width:100%; display:block; max-height:310px; margin:10px auto; color:var(--sr-muted); fill:currentColor}
.sr circle {cursor:help}
.sr .leg {font-size:12px; justify-content:center}
.sr .leg b {overflow-wrap:anywhere}
.sr .sr-empty {text-align:center; padding:38px 12px; margin-top:12px; border-radius:12px; color:var(--sr-muted); background:var(--sr-soft); font-size:13px}
.sr .sr-empty strong {display:block; font-size:15px; color:#465268; margin-bottom:5px}
.sr #academic-performance {scroll-margin-top:95px}
@media(max-width:1240px) {
  .sr .ranking-filters {grid-template-columns:repeat(4,minmax(0,1fr))}
  .sr .kpi {padding:14px; column-gap:9px}
}
@media(max-width:920px) {
  .sr .sr-metrics {grid-template-columns:repeat(2,minmax(0,1fr))}
  .sr .ranking-filters {grid-template-columns:repeat(3,minmax(0,1fr))}
  .sr .ranking-filters .sr-actions {grid-column:span 2}
  .sr .ranking-filters label:has([name=q]) {grid-column:auto}
}
@media(max-width:680px) {
  .sr,.sr .sr-metrics,.sr .fields {gap:10px}
  .sr .box {padding:13px; border-radius:15px}
  .sr .kpi {padding:10px; grid-template-columns:32px 1fr; column-gap:8px}
  .sr .sr-icon {width:32px; height:32px; border-radius:10px}
  .sr .sr-icon svg {width:18px; height:18px}
  .sr .kpi b {font-size:21px}
  .sr h2 {font-size:20px}
  .sr .kpi small {font-size:11px}
  .sr .sr-head {gap:8px}
  .sr .sr-title {flex-basis:160px}
  .sr .sr-head>.sr-icon {display:none}
  .sr .fields {display:grid; grid-template-columns:repeat(2,minmax(0,1fr))}
  .sr .fields.ranking-filters .sr-actions,.sr .fields>button,.sr details .fields label {grid-column:1/-1}
  .sr .sr-actions>* {flex:1}
  .sr .ranking-filters .sr-actions {padding-right:82px}
  .sr .ranking-filters .sr-actions>* {padding-inline:9px}
  /* Keep both controls in normal flow above the mobile bottom navigation. */
  .mobile-business-page .sr .ranking-filters .sr-actions {order:-1; padding-right:0}
  .mobile-business-page .sr .ranking-filters :is(input,select,button,a) {
    scroll-margin-bottom:calc(var(--mobile-bottom-nav-clearance,82px) + env(safe-area-inset-bottom,0px) + 16px)
  }
  .sr .sr-results button,.sr .fields>button,.sr .sr-pages {scroll-margin-bottom:92px}
  .sr .sr-pages {margin-bottom:62px}
  .sr .sr-results .sr-actions {width:100%}
  .sr .fields input,.sr .fields select {padding:6px; font-size:16px}
  .sr .grid svg text {font-size:14px}
  .sr .scroll table td,.sr .scroll table th {padding:10px 7px}
  .sr .scroll .sr-school {width:172px}
  .sr .scroll {overscroll-behavior-x:contain}
  .sr .scroll td:has(input[type=checkbox]) {padding:0}
  .sr input[type=checkbox] {width:19px; height:19px; margin:10px}
  .sr .sr-pages {gap:8px}
}
</style>"""


# AAIE CRM Design System: line icons in the ranking scope only.
_ICONS = {
    "school": "M2 9 12 3l10 6-10 6L2 9Zm4 3v5q6 5 12 0v-5m4-3v8",
    "list": "M4 5h16v14H4z M4 10h16M4 14h16M10 10v9",
    "rank": "M4 20v-9h5v9M9 20V4h6v16m0-12h5v12H4",
    "score": "M3 18l6-7 4 4 8-10m-7 0h7v7",
    "clock": "M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0M12 7v5l3 2",
    "filter": "M3 10a7 7 0 1 1 14 0 7 7 0 1 1-14 0Zm12 5 6 6",
    "compare": "M4 4h6v16H4zM14 4h6v16h-6z",
    "info": "M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0M12 11v5m0-9v.5",
}


def icon(name):
    return (f'<svg aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" '
            f'stroke-width="1.8" stroke-linejoin="round" stroke-linecap="round"><path d="{_ICONS[name]}"/></svg>')


def heading(title, english, symbol, toolbar="", note=""):
    return (f'<div class="sr-head"><span class="sr-icon">{icon(symbol)}</span>'
            f'<div class="sr-title"><small>{english}</small><h2>{title}</h2></div>'
            f'<div class="bar">{toolbar}</div></div>' + (f'<div class="sr-note">{note}</div>' if note else ""))


def status_badge(text):
    if text == "—":
        return text
    tone = " ok" if text == "Released" else ""
    return f'<span class="pill{tone}">{e(text)}</span>'


def e(x):
    return escape(str(x if x is not None else ""),quote=True)


def url(q,path="",**updates):
    return e(BASE+path+"?"+urlencode({k:v for k,v in {**q,**updates}.items() if v not in ("",None)}))


def link(to,label,style="light"):
    return f'<a class="btn {style}" href="{to}">{e(label)}</a>'


def table(headers,rows):
    return ('<div class="scroll" tabindex="0"><table><thead><tr>'+''.join(f'<th>{e(h)}</th>' for h in headers)
        +'</tr></thead><tbody>'+''.join('<tr>'+''.join(f'<td>{x}</td>' for x in row)+'</tr>' for row in rows)
        +'</tbody></table></div>')


def num(r):
    if r and confirmed_median(r) and r["scope"] == "TCE · 已确认":
        return f'{r["value"]:.2f}{r["unit"]}'
    return f'{r["value"]:g}'+(r["unit"] if r["unit"]!="位" else "") if r else "—"


def coverage(r):
    if not r["total"]:
        return "未知"
    return str(r["total"]) + (" 人" if r["metric"] == "ATAR participation" else " 所学校")


def src(r):
    if not r:
        return "—"
    title=e(r["source"])
    return (f'<a target="_blank" rel="noopener noreferrer" href="{e(r["url"])}">{title} ↗</a>' if r["url"] else title)


def delta(a,b):
    if not a or not b or series(a)!=series(b):
        return "—"
    d=int(b["value"]-a["value"])
    return f'<b class="up">↑ {d}</b>' if d>0 else f'<b class="down">↓ {-d}</b>' if d<0 else "持平"


def series(r):
    return (r["state"],r["metric"],r["scope"],r["source"])


# Same publication rules as visible. Build the superseded ID set once
# instead of scanning every historical row again for each result.
PUBLISHED = """b.status='Released' and f.issue='' and f.id not in (
    select n.previous from facts n join batches k on k.id=n.batch
    where n.previous is not null and n.issue='' and k.status='Released')"""


# UI queries do not need the uploaded source payload or audit metadata.
DISPLAY_FIELDS = ("f.id,f.school,f.year,f.state,f.metric,f.unit,f.scope,f.source,"
                  "f.url,f.retrieved,f.total,f.value,f.edition,f.version")


def read(c, preview=False, *, display_only=False):
    if isinstance(c,snapshot.Snapshot):
        if preview:
            raise PermissionError('只读视图不提供预览')
        if c.display_rows is not None:
            return c.display_rows if display_only else [dict(r) for r in c.display_rows]
        return [dict(r) for r in c.execute(
            "select *, 'Released' as status from results order by year desc,id desc")]
    fields = DISPLAY_FIELDS if display_only else "f.*"
    sql = (f"select {fields},b.status,s.kind from facts f "
           "join batches b on b.id=f.batch join sources s on s.name=f.source")
    query = sql + " where " + PUBLISHED
    if preview:
        query += " union all " + sql + " where b.status in ('Pending','Approved') and f.issue=''"

    # Keep the newest ID per series before ordering. Sorting entire evidence
    # rows in SQLite can spill to a temporary B-tree on the staging volume.
    unique = {}
    for row in c.execute(query):
        key = row["school"], row["year"], series(row)
        if key not in unique or row["id"] > unique[key]["id"]:
            unique[key] = row
    ordered = sorted(unique.values(), key=lambda r: (r["year"], r["id"]), reverse=True)
    return [dict(row) for row in ordered]


def pick(rows,yr,metric="rank"):
    candidates=[r for r in rows if r["year"]==yr and (r["metric"]==metric if metric else r["metric"]!="rank")]
    if not candidates:
        return None
    priority=["Median Study Score","Median ATAR","HSC Success Rate","Study Score 40+","Highest ATAR"]
    return min(candidates,key=lambda r:(not confirmed_median(r), r["scope"].endswith(" · 其他来源"),
                         r["scope"] not in ("VCE","HSC"),r["kind"] not in ("official","school"),
                         priority.index(r["metric"]) if r["metric"] in priority else 50))


def latest_score(rows, cutoff, metric=None):
    """Choose an observation, never carry a rank forward or rewrite a year."""
    if metric and not academic(metric):
        return pick(rows, cutoff, metric)
    scores = [f for f in rows if f["year"] <= cutoff and academic(f["metric"])
              and (not metric or f["metric"] == metric)]
    return pick(scores, max(f["year"] for f in scores), metric or None) if scores else None


def history(rows,r,y):
    return next((f for f in rows if r and f["year"]==y and series(f)==series(r)),None)


def selector(q,key,title,options,all_label="全部"):
    opts=[("",all_label)]+(list(options.items()) if isinstance(options,dict) else [(str(o),o) for o in options])
    return f'<label>{title}<select name="{key}">'+''.join(
        f'<option value="{e(k)}" {"selected" if q.get(key)==k else ""}>{e(v)}</option>' for k,v in opts)+'</select></label>'


def field(q,key,label,typ="text"):
    return f'<label>{label}<input name="{key}" type="{typ}" value="{e(q.get(key,""))}"></label>'


CRICOS_LABELS={"Valid":"已核实注册","Unknown":"尚未核实","Invalid":"注册无效"}


def comparison_picker(schools,q):
    """Only instantiate the full directory when the user opens the picker."""
    choices=[(s["id"],f'{s["name"]} · {s["state"]} · {s["suburb"]}') for s in schools]
    prompt="可从其他页面或州选择学校，连同下方勾选的学校最多 5 所"
    summary="添加其他学校进行对比"
    if len(choices)<=100 or q.get("picker")=="1":
        options="".join(f'<option value="{sid}">{e(text)}</option>' for sid,text in choices)
        opened=" open" if q.get("picker")=="1" else ""
        return f'<details id="sr-picker"{opened}><summary>{summary}</summary><div class="fields"><label>{prompt}<select style="height:160px" multiple name="id">{options}</select></label></div></details>'
    # Text-only option labels. Never parse school names as markup. With JS
    # disabled the ordinary GET link opens the same native multi-select.
    data=json.dumps(choices,ensure_ascii=False,separators=(",",":")).replace("<","\\u003c")
    return f"""<details><summary>{summary}</summary>
    <a href="{url(q,picker='1')}#sr-picker">加载学校列表</a>
    <div class="fields" hidden><label>{prompt}<select style="height:160px" multiple name="id"></select></label></div>
    <script type="application/json">{data}</script>
    <script>
    (()=>{{
      const box=document.currentScript.parentElement;
      function populate(){{
        if (!box.open) return;
        const select=box.querySelector('select');
        const items=JSON.parse(box.querySelector('script[type="application/json"]').textContent);
        const fragment=document.createDocumentFragment();
        for (const [id,text] of items) fragment.append(new Option(text,id));
        select.append(fragment);
        select.closest('.fields').hidden=false;
        box.querySelector('a').hidden=true;
        box.removeEventListener('toggle',populate);
      }}
      box.addEventListener('toggle',populate);
      populate();
    }})();
    </script></details>"""


def school_list(c,q,rows,admin=False):
    # Old bookmarks must not silently narrow the list with filters that are no longer visible.
    if not q.get("export"):
        q={k:v for k,v in q.items() if k not in ("directory","source","scope","edition","area","mode")}
    schools=accessible(c,rows)
    # The page always shows the latest score up to the selected year.
    # Keep explicit export requests compatible with the original annual format.
    latest=not q.get("export") or q.get("mode")=="latest"
    published=isinstance(c,snapshot.Snapshot)
    stamp,regs=snapshot.registry(c) if published else registry(schools)
    registrations={s["id"]:"Valid" if regs.get(s["id"],("",[]))[0]=="已核对" else s["cricos"] for s in schools}
    options={k:v for k,v in CRICOS_LABELS.items() if k!="Invalid" or k in registrations.values()}
    if not q.get("export") and q.get("cricos") not in options:
        q.pop("cricos",None)
    pool=defaultdict(list)
    for r in rows:
        pool[r["school"]].append(r)
    years=sorted({2024,2025,2026}|{r["year"] for r in rows},reverse=True)
    y=int(q.get("year") or max((r["year"] for r in rows if r["metric"]=="rank"),default=max((r["year"] for r in rows),default=years[0])))
    output=[]
    lower=int(q["lo"]) if q.get("lo") else None
    upper=int(q["hi"]) if q.get("hi") else None
    bounded=lower is not None or upper is not None
    metric=q.get("metric") or None
    auxiliary=bool(metric and not academic(metric))
    for s in schools:
        sid=s["id"]
        if q.get("directory") and q["directory"]!=("独立目录" if sid<0 else "CRM"):
            continue
        if q.get("cricos") and q["cricos"]!=registrations[sid]:
            continue
        if any(q.get(k) and q[k]!=str(s[k]) for k in ("state","sector","international")):
            continue
        if q.get("q","").casefold() not in s["name"].casefold() or q.get("area","").casefold() not in " ".join(s[k] or "" for k in ("city","region","suburb","postcode")).casefold():
            continue
        fs=[f for f in pool[sid] if all(not q.get(k) or q[k]==f[k] for k in ("source","scope","edition"))]
        # A school can have separate ranks for different cohorts and publishers.
        ranks=[f for f in fs if f["metric"]=="rank" and f["year"]==y
               and (lower is None or f["value"]>=lower)
               and (upper is None or f["value"]<=upper)]
        rank=pick(ranks,y)
        if bounded and not rank:
            continue
        scores=[f for f in fs if academic(f["metric"])]
        background=[f for f in fs if f["metric"]!="rank" and not academic(f["metric"])]
        extra=pick(background,y,metric if auxiliary else None)
        score=None if auxiliary else (latest_score if latest else pick)(scores,y,metric)
        if metric and not (extra if auxiliary else score):
            continue
        if any(q.get(k) for k in ("scope","source","edition")) and not (rank or score or extra):
            continue
        output.append((s,rank,score,extra,fs))
    def order(x):
        s,r,m,extra,_=x
        if auxiliary:
            m=extra
        if q.get("sort")=="学校名称":
            return s["name"]
        if q.get("sort")=="成绩降序":
            return (not m,-m["year"] if latest and m else 0,series(m) if m else (),-m["value"] if m else 0)
        return (s["state"],not r,series(r) if r else (),r["value"]*(-1 if q.get("sort")=="排名降序" else 1) if r else 0)
    output.sort(key=order)
    pages=max(1,math.ceil(len(output)/25))
    p=max(1,min(pages,int(q.get("p") or 1)))
    headers=["学校","州","类型","国际生","CRICOS","排名","上年","变动","近三年","成绩","排名来源","成绩来源","口径","更新","审核"]
    if latest:
        headers+=["查询截至年度","成绩实际年度","成绩状态","成绩来源网址","成绩采集日期"]
    if stamp:
        headers+=["注册快照","CRICOS 机构号","高中课程号"]
    headers+=["辅助指标","辅助来源","辅助口径","辅助来源网址","辅助采集日期","辅助审核"]
    provider_col=headers.index("CRICOS 机构号") if stamp else None
    records=[]
    # Counts and ordering use the entire result. Only exports need every
    # school's trend, formatted values and registration details.
    visible=output if q.get("export") else output[(p-1)*25:p*25]
    trends=[]
    for s,r,m,extra,fs in visible:
        trend=[history(fs,r,t) if r else pick(fs,t) for t in range(y-2,y+1)]
        prev=trend[1] or pick(fs,y-1)
        trends.append((prev,trend))
        reg,sites=regs.get(s["id"],("",[]))
        confirmed=reg=="已核对"
        records.append([label(s),s["state"],s["sector"],international(s),registrations[s["id"]],
          num(r) if r else "Not Published",num(prev),delta(r,prev).split(">")[1].split("<")[0] if delta(r,prev).startswith("<") else delta(r,prev),
          " / ".join(num(f) for f in trend),m["metric"]+" "+num(m) if m else "Data Unavailable",
          r["source"] if r else "",m["source"] if m else ""," / ".join(f["scope"] for f in [r,m] if f),
          max((f["retrieved"][:10] for f in [r,m] if f),default="—")," / ".join(dict.fromkeys(f["status"] for f in (r,m) if f)) or "—"])
        if latest:
            records[-1]+=[str(y),str(m["year"]) if m else "",
                          ("当届" if m["year"]==y else "往届 · 当届暂无该项") if m else "暂无可用数据",
                          m["url"] if m else "",m["retrieved"][:10] if m else ""]
        if stamp:
            records[-1]+=[stamp,sites[0]["provider"] if confirmed else "",
                          " / ".join(sorted({x["course"] for x in sites})) if confirmed else ""]
        records[-1]+=[extra["metric"]+" "+num(extra),extra["source"],extra["scope"],
                      extra["url"],extra["retrieved"][:10],extra["status"]] if extra else [""]*6
    if q.get("export"):
        return [headers]+records
    filters=(selector({**q,"year":str(y)},"year","年度",years,"最新")
        +selector(q,"state","州或领地",STATES)
        +field(q,"q","学校名称")+selector(q,"sector","学校类型",["Government","Catholic","Independent","Unknown"])
        +selector(q,"international","国际生",["1","0"]).replace('>1</option>', '>接收</option>').replace('>0</option>', '>不接收</option>')
        +selector(q,"cricos","CRICOS 注册状态",options)
        +selector(q,"metric","成绩指标",sorted(set(UNITS)-{"rank"}))
        +field(q,"lo","起始名次","number")+field(q,"hi","截至名次","number")
        +selector(q,"sort","排序",["排名降序","学校名称","成绩降序"],"州内排名升序"))
    context={k:q[k] for k in ("preview",) if q.get(k)}
    hidden=''.join(f'<input type="hidden" name="{k}" value="{e(v)}">' for k,v in context.items())
    toolbar="" if published else link(url(q,export="csv",mode="latest"),"CSV")+link(url(q,export="xlsx",mode="latest"),"Excel")
    if admin and not published:
        toolbar+=link(BASE+"/manage","数据审核")
        toolbar+=link(url(q,preview="" if context else "1"),"已发布视图" if context else "待审预览","")
    note=f"排名和辅助指标仅显示 {y} 年数据，跨州名次不可直接比较。学术成绩显示截至 {y} 年的最新可用成绩，并标注实际年份。"
    body='<div class="box">'+heading("学校排名", "School Rankings", "school", toolbar, note)
    body+=f"""<form class="fields ranking-filters" aria-label="学校排名筛选">{hidden}{filters}
        <div class="sr-actions"><button>{icon("filter")}筛选</button>{link(url(context),"重置")}</div></form>"""
    if stamp:
        body+=f'<div class="sr-note">{icon("info")}<span>CRICOS 高中课程核对日期为 {e(stamp)}。尚未核实不代表未注册，已注册不保证有招生名额。</span></div>'
    body+='</div>'
    count=sum(bool(x[1]) for x in output)
    summary=[("list","符合条件",len(output)),("rank",str(y)+" 有排名",count),
             ("score","有学术成绩",sum(bool(x[2]) for x in output)),("clock","未公布排名",len(output)-count)]
    body+='<div class="sr-metrics">'+''.join(
        f'<div class="kpi"><span class="sr-icon">{icon(symbol)}</span><small>{a}</small><b>{b}</b></div>'
        for symbol,a,b in summary)+'</div>'
    html=[]
    for i,(s,r,m,extra,_) in enumerate(visible):
        prev,trend=trends[i]
        sid=s["id"]
        detail=url(context,"/compare",id=sid,year=y) if published or sid<0 else f'/schools/{sid}?'+urlencode({"year":y,**context})+'#academic-performance'
        row=list(map(e,records[i]))
        meta=" · ".join(filter(None,(e(s["suburb"]),row[2],"国际生 "+row[3])))
        row[0]=f'<a href="{detail}">{e(s["name"])}</a><small>{meta}</small>'
        registration=CRICOS_LABELS.get(row[4],"尚未核实")
        row[0]+=f'<small>CRICOS {registration}</small>'
        if provider_col and row[provider_col]:
            row[0]+=f'<small>机构号 {row[provider_col]} · 课程号 {row[provider_col+1]}</small>'
        row[0]=f'<div class="sr-school">{row[0]}</div>'
        row[5]=f'<b class="rank">{num(r)}</b>' if r else '<span class="pill">Not Published</span>'
        row[7]=delta(r,prev)
        if prev and r and series(prev)!=series(r):
            row[6]+='<small>不可直接比较</small>'
        row[8]=' / '.join(f'<span title="{y-2+j if f else ""}">{num(f)}</span>' for j,f in enumerate(trend))
        row[9]=f'<b>{num(m)}</b><small>{e(m["metric"])}</small>' if m else '<small>Data Unavailable</small>'
        if m:
            when=f'{m["year"]} 年' if m["year"]==y else f'{m["year"]} 年 · {y} 年暂无该项'
            row[9]+=f'<small>{when} · 采集 {e(m["retrieved"][:10])}</small>'
        html.append([f'<input type="checkbox" aria-label="{e(s["name"])}" value="{sid}" name="id">',row[5],row[0],row[1],row[7],row[9],row[8],row[6],row[13],status_badge(records[i][14]),
            f'{row[-6]}<small>{row[-2]} · {row[-1]}</small>' if extra else "—"])
    body+=f'<div class="box"><form action="{BASE}/compare">{hidden}<input type="hidden" name="year" value="{y}"><div class="sr-results"><h3>排名结果<small>{y} 年 · 共 {len(output)} 所</small></h3><div class="sr-actions"><button>{icon("compare")}比较所选学校（最多 5 所）</button></div></div>'
    body+=comparison_picker(schools,q)
    body+=table(["","名次","学校 / 类型 / 国际生","州","变化","学术成绩",f"{y-2}–{y}","上年","更新","审核","辅助指标"],html)
    if not html:
        body+='<div class="sr-empty"><strong>没有符合条件的学校</strong>请调整筛选条件，或重置后重新查询。</div>'
    body+='</form><nav class="bar sr-pages" aria-label="排名结果翻页">'+link(url(q,p=max(1,p-1)),"上一页")+f'{p} / {pages}'+link(url(q,p=min(pages,p+1)),"下一页")+'</nav></div>'
    return body


def chart(schools,rows,years,metric):
    palette={sid:COLORS[i] for i,sid in enumerate(schools)}
    rank=metric=="rank"
    data=defaultdict(dict)
    for f in rows:
        if f["year"] in years and f["metric"]==metric:
            data[(f["school"],series(f))].setdefault(f["year"],f)
    if not data:
        return '<div class="sr-empty"><strong>该时段暂无可用记录</strong>Data Unavailable</div>'
    maximum=max(f["value"] for points in data.values() for f in points.values())
    lower=1 if rank else 0
    upper=max(lower+1,math.ceil(maximum))
    svg='<svg viewBox="0 0 480 222" role="img" aria-label="'+e(metric)+'">'
    ticks=min(4,upper-lower) if rank else 4
    for i in range(ticks+1):
        v=lower+(upper-lower)*(i if rank else ticks-i)/ticks
        if rank:
            v=round(v)
        y=18+164*((v-lower)/(upper-lower) if rank else i/ticks)
        svg+=f'<path d="M48 {y} H451" stroke="#e4e9f2"/><text x="39" y="{y+4}" fill="#65738c" text-anchor="end" font-size="11">{v:g}</text>'
    for i,t in enumerate(years):
        if i%math.ceil(len(years)/7)==0:
            svg+=f'<text x="{60+375*i/max(1,len(years)-1)}" y="209" font-size="12" text-anchor="middle">{t}</text>'
    legend=""
    for (sid,key),points in data.items():
        color=palette[sid]
        legend+=f'<b style="color:{color}">● {e(schools[sid]["name"])}</b>'
        prev=None
        for i,t in enumerate(years):
            f=points.get(t)
            if not f:
                prev=None
                continue
            x=60+375*i/max(1,len(years)-1)
            ratio=(f["value"]-lower)/(upper-lower)
            y=18+164*(ratio if rank else 1-ratio)
            if prev:
                svg+=f'<path d="M{prev} L{x} {y}" stroke="{color}" stroke-width="2.4"/>'
            other=pick([r for r in rows if r["school"]==sid],t,None if rank else "rank")
            tip=f'{t} · {schools[sid]["name"]} · {metric} {num(f)}'
            if other:
                tip+=f' · {other["metric"]} {num(other)}'
            svg+=f'<circle cx="{x}" cy="{y}" r="5" tabindex="0" fill="{color}" stroke="white"><title>{e(tip)}</title></circle>'
            prev=f"{x} {y}"
    return svg+'</svg><div class="leg">'+legend+'</div>'


def performance(c,q,ids,rows):
    if not 1<=len(ids)<=5:
        raise ValueError("请选择 1 至 5 所学校")
    schools={s["id"]:s for s in accessible(c,rows) if s["id"] in ids}
    if set(schools)!=set(ids):
        raise ValueError("学校不在当前高中目录中")
    rows=[f for f in rows if f["school"] in schools]
    last=int(q.get("year") or max((f["year"] for f in rows),default=2026))
    rows=[f for f in rows if f["year"]<=last]
    span=q.get("span","3")
    start=min([last]+[f["year"] for f in rows]) if span=="all" else last-(4 if span=="5" else 2)
    years=list(range(start,last+1))
    metrics=sorted({f["metric"] for f in rows}-{"rank"})
    metric=q.get("metric") or ("Median Study Score" if "Median Study Score" in metrics else "Median ATAR")
    action=BASE+"/compare" if isinstance(c,snapshot.Snapshot) or len(ids)>1 or ids[0]<0 else "/schools/"+str(ids[0])
    hidden=''.join(f'<input type="hidden" name="id" value="{sid}">' for sid in ids)
    if q.get("preview")=="1":
        hidden+='<input type="hidden" name="preview" value="1">'
    controls=selector(q,"span","时段",["5","all"],"近 3 年").replace(">5</",">近 5 年</").replace(">all</",">全部历史</")
    controls+=selector({**q,"metric":metric},"metric","成绩",metrics,"默认指标")
    title = "学术成绩" if len(schools)==1 else "学校成绩对比"
    back = link(url({"preview":q.get("preview")}), "全国查询")
    body='<div class="box" id="academic-performance">'+heading(title, "Academic Performance", "score", back)
    body+=f'<form class="fields" action="{action}#academic-performance">{hidden}<input type="hidden" name="year" value="{last}">{controls}<button>更新图表</button></form>'
    summary=[]
    for sid,s in schools.items():
        fs=[r for r in rows if r["school"]==sid]
        a=pick(fs,last)
        m=latest_score(fs,last)
        display_name=" · ".join(filter(None,(s["name"],s["suburb"])))
        summary.append([e(display_name),e(s["state"]),e(s["sector"]),international(s),
            num(a) if a else "Not Published",delta(a,history(fs,a,last-1)),
            (str(m["year"])+" 年 "+e(m["metric"])+" "+num(m)+("<small>往届成绩</small>" if m["year"]<last else "")
             +f'<small>{e(m["retrieved"][:10])}</small>') if m else "Data Unavailable"]
            +[num(pick(fs,last,k)) for k in ("Median ATAR","Median Study Score","HSC Success Rate","ATAR ≥90%","ATAR ≥95%","ATAR ≥99%")])
    body+=table(["学校","州","类型","国际生",str(last)+" 排名","变化","最新成绩",*[str(last)+" "+k for k in ("Median ATAR","Median Study Score","HSC Success Rate","90+","95+","99+")]],summary)
    body+='<small>不同组的成绩分图展示，不能直接比较。缺失年份断线，— 表示无可用数据。</small></div>'
    adopted={(f["school"],f["year"]) for f in rows if confirmed_median(f)}
    def decision(f):
        if confirmed_median(f):
            return "采用值"
        if f["metric"]=="Median ATAR" and (f["school"],f["year"]) in adopted:
            return "参考值"
        return ""
    body+='<div class="grid sr-charts">'
    for k in ("rank",metric):
        groups=defaultdict(list)
        for f in rows:
            if f["metric"]==k and f["year"] in years and decision(f)!="参考值":
                groups[series(f)].append(f)
        for index,key in enumerate(groups or [("","","","")],1):
            subset=[f for f in rows if decision(f)!="参考值" and (f["metric"]!=k or series(f)==key)]
            title="排名 · 第 1 名在上方" if k=="rank" else k
            group=key[0]+(f" · 第 {index} 组" if len(groups)>1 else "")
            body+=f'<div class="box"><h3>{e(title)}</h3><small>{e(group)}</small>'+chart(schools,subset,years,k)+'</div>'
    body+='</div><div class="box"><h3>历年明细</h3>'
    return body+table(["年度","学校","指标","数值","更新","审核"],
        ([r["year"],e(schools[r["school"]]["name"]),e(r["metric"]),num(r)+(f'<small>{decision(r)}</small>' if decision(r) else ""),e(r["retrieved"][:10]),status_badge(r["status"])] for r in rows))+'</div>'


def warning(preview):
    return '<div class="warn">管理员预览 · 包含待审核数据，仅供核对，尚未发布</div>' if preview else ""


def panel(sid,query,admin,school=None):
    if sid <= 0 or not enabled():
        return ""
    try:
        with closing(connect()) as c:
            identity=c.execute("select name,state from directory where id=?",(sid,)).fetchone()
            if not identity:
                return ""
            if isinstance(c,snapshot.Snapshot):
                admin=False
                if school is None or (identity[0],identity[1]) != (school["school_name"],school["state"]):
                    return ""
            q={k:v[0] for k,v in query.items() if k in ("span","year","metric","preview") and v}
            preview=admin and q.get("preview")=="1"
            if not preview:
                q.pop("preview",None)
            return CSS+'<section class="sr">'+warning(preview)+performance(c,q,[sid],read(c,preview,display_only=True))+'</section>'
    except (ValueError,sqlite3.Error,KeyError,TypeError,IndexError,OSError,RuntimeError,OverflowError):
        return '<p>Academic Performance · Data Unavailable</p>'


def download(handler,rows,ext,name):
    safe=[[("'"+v if isinstance(v,str) and v.lstrip().startswith(("=","+","-","@")) else v) for v in r] for r in rows]
    if ext=="xlsx":
        from openpyxl import Workbook
        book=Workbook()
        for row in safe:
            book.active.append(row)
        out=io.BytesIO()
        book.save(out)
        data=out.getvalue()
        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    else:
        ext="csv"
        out=io.StringIO()
        csv.writer(out).writerows(safe)
        data=out.getvalue().encode("utf-8-sig")
        mime="text/csv; charset=utf-8"
    handler.send_response(200)
    handler.send_header("Content-Type",mime)
    handler.send_header("Cache-Control","no-store")
    handler.send_header("Content-Disposition",f'attachment; filename="{name}.{ext}"')
    handler.send_header("Content-Length",str(len(data)))
    handler.end_headers()
    handler.wfile.write(data)


def manage(c,q,csrf):
    token=f'<input type="hidden" name="csrf" value="{e(csrf)}">'
    body=f"""<div class="box"><div class="bar"><h2>Ranking Data Management</h2>
    {link(BASE+"/manage?gaps=1","下载逐校缺口")}{link(BASE+"?preview=1&mode=latest","最新可用成绩")}{link(BASE+"?preview=1","待审预览")}{link(BASE,"已发布视图")}</div>
    <form class="fields" method="post" enctype="multipart/form-data">{token}
    <label>CSV / Excel / JSON<input type="file" name="source" required></label>
    <button name="action" value="dry">Dry Run · 下载差异</button><button name="action" value="import">入待审区</button>
    {link(BASE+"/manage?template=1","模板")}</form>
    <form method="post">{token}<button name="action" value="check">检查授权来源文件</button></form>
    <small>导入不会发布。请先核对学校、来源、年份及统计口径。异常行可下载更正后重新导入。</small></div>"""
    report=ROOT/"latest-increment.json"
    if report.is_file() and report.resolve()==report and report.stat().st_size<=65536:
        try:
            result=json.loads(report.read_bytes())
            total=result["years"]["all"]
            body+=f"""<div class="box"><h3>最近一次增量核查</h3>
            <small>{e(result['stamp'])} · 待审预览口径 · 同一学校跨年只计一次</small>
            新增学术成绩 {int(total['new_academic'])} 条 · 首次有成绩 {int(total['first_schools'])} 校
            （其中 CRM {int(total['first_crm'])} 校） · CRM 暂无学术成绩 {int(total['crm_missing'])} 校
            <small>{e(" · ".join(f'{k} {v}' for k,v in result['checks'].items()))}</small></div>"""
        except (ValueError,KeyError,TypeError,AttributeError):
            body+='<div class="warn">增量报告格式异常，请核查最近一次任务。</div>'
    body+='<details class="box"><summary>来源文件与待审记录说明</summary>先下载模板，填写学校 ID 或 ACARA 编号。学校改名、合并及校区归属需要人工核对。更正时从原始行导出，保留正确的编号、年份、来源与口径，清除已解决的 hold 字段，重新执行 Dry Run。PNO 不作为名次。来源类型为 official、school、third_party_rank 或 third_party_results。版本为 complete、provisional 或 corrected。<p>'+e(" · ".join(UNITS))+'</p></details>'
    if q.get("batch"):
        bid=int(q["batch"])
        b=c.execute("select * from batches where id=?",(bid,)).fetchone()
        if not b:
            raise ValueError("批次不存在")
        rows=list(c.execute("""select f.*,s.name,p.value old,src.kind from facts f left join directory s on s.id=f.school
                     left join sources src on src.name=f.source
                     left join facts p on p.id=f.previous where f.batch=? order by f.issue desc,f.id""",(bid,)))
        if q.get("raw"):
            raw=[json.loads(r["raw"]) for r in rows]
            keys=list(dict.fromkeys(k for r in raw for k in r))
            return [keys]+[[r.get(k,"") for k in keys] for r in raw]
        actions={"Pending":["Approved","Rejected"],"Approved":["Released","Rejected"],"Rejected":["retry"],"Released":["Reverted"],"Reverted":[]}
        if b["status"]=="Pending" and any(r["issue"] for r in rows):
            actions["Pending"]=["split","Rejected"] if any(not r["issue"] for r in rows) else ["Rejected"]
        if b["status"]=="Pending" and confirmed_rows(c,rows):
            actions["Pending"]=["split_confirmed","Rejected"]
            body+='<p>已确认值可单独送审。其他来源留在原批次待核，两批均不会自动发布。</p>'
        labels={"split_confirmed":"拆出已确认值","retry":"重新处理","split":"拆出可审核行","Approved":"审核批准","Rejected":"拒绝","Released":"发布至隔离库","Pending":"重新送审","Reverted":"回滚批次"}
        buttons=''.join(f'<button name="action" value="{k}">{labels[k]}</button>' for k in actions[b["status"]])
        body+=f'<div class="box"><h3>#{bid} · {e(b["filename"])} · {e(b["status"])}</h3>'
        body+=link(url(q,"/manage",raw=1),"下载原始行")+link(BASE+"/manage","全部批次")
        if buttons:
            body+=f'<form method="post" class="fields">{token}<input type="hidden" name="batch" value="{bid}"><label>审核说明<input name="reason" required></label>{buttons}</form>'
        body+=table(["操作","时间","操作人","说明"],([e(r[k]) for k in ("action","stamp","actor","reason")] for r in c.execute("select * from events where batch=?",(bid,))))
        body+=table(["行 ID","学校","年份","指标","旧值","新值","口径","来源","版本","校验","原始记录"],
            ([r["id"],e(r["name"] or "待匹配"),r["year"] or "—",e(r["metric"]),e(r["old"]),num(r) if r["value"]!=None else "—",
              e(r["scope"]),src(r),r["version"],e("PNO · 不作为名次" if "PNO" in r["issue"] else r["issue"] or r["verification"]),
              '<details><summary>证据</summary><div style="white-space:normal;width:360px;overflow-wrap:anywhere">'+e(r["raw"])+'</div></details>'] for r in rows))
        return body+"</div>"
    stats=[]
    published=c.execute("select f.state,f.year,count(distinct f.school) from facts f "
                        "join batches b on b.id=f.batch where f.metric='rank' and "
                        +PUBLISHED+" group by f.state,f.year")
    counts={(state,year):count for state,year,count in published}
    for state in STATES:
        total=c.execute("select count(*) from directory where state=?",(state,)).fetchone()[0]
        year=c.execute("select max(year) from facts where state=? and issue='' ",(state,)).fetchone()[0]
        rank=counts.get((state,year),0)
        matches=c.execute("""select count(distinct school),sum(school is null),sum(issue like '%冲突%'),sum(previous is not null),
            count(distinct case when metric='rank' and issue='' then school end) from facts where state=? and year=?""",(state,year)).fetchone()
        run=c.execute("select * from runs where state=? order by id desc limit 1",(state,)).fetchone()
        stats.append([state,year or "Pending",total,f"{rank}/{total}" if total else "—",matches[4],total-rank,*[x or 0 for x in matches[:4]],
                     *([e(run[k]) for k in ("source","status","detail","stamp","due")] if run else ["—"]*5)])
    body+='<div class="box"><h3>各州最新年度 · CRM 与独立学校目录</h3>'+table(["州","年份","学校","已发布排名","候选排名校","缺排名","匹配校","原始未匹配行","冲突","更正","采集源","状态","详情","检查时间","下次应查"],stats)+'</div>'
    batches=c.execute("""select b.id,b.filename,b.created,b.status,count(*) n,sum(f.issue!='') issues,
        sum(f.metric='rank' and f.previous is null and f.issue='') additions,sum(f.previous is not null) changes
        from batches b join facts f on f.batch=b.id group by b.id order by b.id desc""")
    body+='<details class="box"><summary>最近 80 次采集记录</summary>'+table(["州","来源","结果","说明","检查时间","下次应查","批次"],([e(r[k]) for k in ("state","source","status","detail","stamp","due","batch")] for r in c.execute("select * from runs order by id desc limit 80")))+'</details>'
    return body+'<div class="box"><h3>历史导入与版本</h3>'+table(["批次","来源文件","导入时间","审核状态","行数","需检查","新增排名","更正"],
        ([link(BASE+"/manage?batch="+str(r["id"]),"#"+str(r["id"]))]+[e(r[k]) for k in r.keys()[1:]] for r in batches))+'</div>'


def request(h,method,admin):
    path=h.parsed.path
    management=path==BASE+"/manage"
    if snapshot.target():
        if method!="GET" or management or "preview" in h.query or "export" in h.query:
            raise PermissionError("仅支持查询")
        admin=False
    if management and not admin:
        raise PermissionError
    q={k:v[0] for k,v in h.query.items() if v}
    preview=q.get("preview")=="1"
    if preview and not admin:
        raise PermissionError
    with closing(connect(method=="POST")) as c:
        if method=="POST":
            if not management or not admin:
                raise PermissionError
            action=h.form["action"]
            actor=str(h.user["id"])
            if action=="check":
                from .intake import check
                check(c,True)
                return h.flash_redirect(path,"检查完成")
            if action in ("dry","import"):
                upload=next((f for f in h.files if f.field_name=="source"),None)
                if not upload:
                    raise ValueError("请选择文件")
                bid,report=stage(c,upload.filename,upload.data,actor,action=="dry")
                if action=="dry":
                    return download(h,[["行","ID","学校","年度","指标","范围","来源","原值","新值","处理"]]+
                        ([report] if isinstance(report[0],str) else report),"csv","dry-run")
            else:
                bid=int(h.form["batch"])
                handlers={"retry":reprocess,"split":split_valid,"split_confirmed":split_confirmed}
                if action in handlers:
                    bid=handlers[action](c,bid,actor,h.form.get("reason",""))
                else:
                    transition(c,bid,action,actor,h.form.get("reason",""))
            if not bid:
                return h.flash_redirect(path,"已有相同指标，没有新变化")
            return h.flash_redirect(path+"?batch="+str(bid),"批次已处理")
        if method!="GET":
            raise ValueError("请求方式无效")
        if management:
            if q.get("gaps")=="1":
                from datetime import date
                return download(h,gaps(c,read(c,True),int(q.get("year") or date.today().year),ROOT),"csv","review-gaps")
            if q.get("template"):
                return download(h,[["school_id","acara","name","state","year","metric","value","unit","scope","source","kind","url","published","total","edition"]],"csv","template")
            body=manage(c,q,h.csrf)
            if isinstance(body,list):
                return download(h,body,"csv","batch")
        elif path==BASE+"/compare":
            ids=list(dict.fromkeys(int(x) for x in h.query.get("id",[])))
            body=performance(c,q,ids,read(c,preview,display_only=True))
        else:
            body=school_list(c,q,read(c,preview,display_only=True),admin)
            if q.get("export"):
                return download(h,body,q["export"],"pending-preview" if preview else "rankings")
        return CSS+'<section class="sr">'+warning(preview)+body+'</section>'

