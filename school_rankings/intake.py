"""Read-only school snapshot adapter and restricted staging inbox."""
from .adapters import normalize
from collections import defaultdict,Counter
from contextlib import closing
from datetime import timedelta, date
import json,re,io,hashlib,time
from academic_groups import METRICS,values
from . import ROOT,STATES,connect,now,match,norm,stage,parse

VCAA_2024="https://vcaa.vic.edu.au/sites/default/files/Documents/statistics/2024/2024SeniorSecondaryCompletionAndAchievementInformation.xlsx"
LABELS={"median_score":"Median Study Score","top_scores_percentage":"Study Score 40+","result_metric_value":"VCE completion"}


def directory(c,schools):
    for s in schools:
        levels=s["year_levels"] or ""
        if ("Language" in s["school_type"] or not re.search(r"\b1[12]\b|Secondary|Senior High",levels,re.I)):
            continue
        sector=s.get("sector") or ("Government" if s["sector_key"]=="public" else "Unknown")
        ac=s.get("acara") or ""
        c.execute("insert or ignore into directory values(?,?,?,?,?,?,?,?,?,?,?,?)",
                  (s["id"],s["school_name"],s["state"],sector,s["city_name"],s["region"],s["suburb"],
                   s["postcode"],s["international_student_available"],s.get("cricos_status","Unknown"),
                   ac if "," not in ac else None,levels))


def workbook(data,url):
    from openpyxl import load_workbook
    book=load_workbook(io.BytesIO(data),read_only=True,data_only=True)
    try:
        sheet=book.active
        year=re.fullmatch(r"(\d{4}) SSCAI",sheet.title.strip()).group(1)
        lines=iter(sheet.values)
        headers=next(row for row in lines if row[0]=="School")
        if not set(METRICS.values())<=set(headers):
            raise ValueError("VCAA 字段已变化")
        for row in lines:
            if not row[0] or not row[2]:
                continue
            for key,val in values(dict(zip(headers,row))).items():
                if val:
                    yield dict(name=row[0],locality=row[2],state="VIC",year=year,scope="VCE",metric=LABELS[key],
                               value=val,source="VCAA SSCAI",kind="official",url=url)
    finally:
        book.close()


def atar(sid,state,year,scope,metrics,url,digest,**extra):
    for key,val in metrics.items():
        metric={"highest":"Highest ATAR","average":"Average ATAR","median":"Median ATAR",
                "perfect":"Perfect scores","cohort":"Cohort"}.get(key,"ATAR "+key)
        yield dict(school_id=sid,state=state,year=year,scope=scope,metric=metric,value=val,
                   source="School · "+str(sid),kind="school",url=url,evidence=digest,**extra)


def initial(c):
    d=json.loads((ROOT/"snapshot.json").read_text())
    with c:
        directory(c,d["schools"])
    groups=defaultdict(list)
    excluded=Counter()
    names={r["id"]:r for r in c.execute("select * from directory")}
    def add(r,hold=False):
        sid=r.get("school_id")
        if sid in names:
            r["acara"]=names[sid]["acara"]
        if not sid or sid not in names or hold:
            r["hold"]="需核对学校或校区"
        groups[(r["state"],str(r["year"]),r["kind"],"review" if r.get("hold") else "matched")].append(r)

    for r in d["academic"]:
        sid=r["school_id"]
        source=r["source_name"]
        year=r["data_year"]
        base=dict(school_id=sid,state=r["state"],year=year,source=source,url=r["source_url"],
                  evidence="CRM #"+str(r["id"]),retrieved=r["imported_at"],original_name=r["school_name_raw"])
        if source=="VCAA SSCAI" and r["is_latest_verified"]:
            for key,title in LABELS.items():
                if re.fullmatch(r"\d+(\.\d+)?",str(r[key])):
                    add(dict(base,scope="VCE"+(" · "+r["display_name"] if r["group_id"] else ""),
                             metric=title,value=r[key],kind="official"))
        elif source=="Better Education" and r["rank"]:
            trend="Compare/Trend" in r["result_metric_name"]
            if not trend and year!="2026":
                excluded["NSW 排名缺少口径与网址"]+=1
                continue
            add(dict(base,scope=r["ranking_system"]+(" · Compare/Trend" if trend else " · 2026 截图"),
                     kind="third_party_rank",metric="rank",value=r["rank"],
                     edition="complete" if trend else "provisional"))
        else:
            excluded[source+" "+year]+=1
    raw=(ROOT/"2024.xlsx").read_bytes()
    for r in workbook(raw,VCAA_2024):
        sid=match(c,r)
        if sid and norm(names[sid]["suburb"] or "")==norm(r["locality"]):
            r["school_id"]=sid
        add(r,not r.get("school_id"))
    for r in d["atar"]:
        for x in atar(r["school_id"],"VIC",r["year"],r["scope"],{r["metric"]:r["value"]},
                      r["source_url"],r["digest"],published=r["published"],retrieved=r["fetched"]):
            add(x)
    for r in json.loads((ROOT/"atar-new.json").read_text()):
        for x in atar(r["school_id"],r["state"],r["year"],r["scope"],r["metrics"],
                      r["source"]["url"],r["source"]["sha256"],name=r["name"],postcode=r["postcode"]):
            add(x)
    nesa=json.loads((ROOT/"nesa.json").read_text())
    for r in nesa["rows"]:
        add(dict(school_id=r["crm_school_id"],original_name=r["name"],state="NSW",year=nesa["year"],
            metric="HSC Distinguished Achievers",value=r["entries"],scope="HSC · main school",
            source="NESA",url=nesa["source"],kind="official"))
    for key,records in sorted(groups.items(),key=lambda t:STATES.index(t[0][0])):
        bid,report=stage(c,"-".join(key)+".json",json.dumps(records,ensure_ascii=False).encode(),"review-import")
        print(bid,key,len(records))
    (ROOT/"excluded.json").write_text(json.dumps(excluded,ensure_ascii=False,indent=2))


def next_due(today):
    due=today+timedelta(days=1 if today.month in (11,12,1,2) else 7)
    return min(due,date(today.year,11,1)) if today.month==10 else due


def check(c,force=False):
    from .feeds import poll
    from .bridge import consume
    from .school_import import consume as consume_schools
    consume(c)
    today=date.today()
    for state in STATES:
        folder=ROOT/"inbox"/state
        if not force and c.execute("select 1 from runs where state=? and due>? and status!='Failed' and source not like 'https://% · %'",(state,today.isoformat())).fetchone():
            continue
        files=sorted(folder.glob("*")) if folder.is_dir() and not folder.is_symlink() else []
        if state=="VIC":
            # Reuse only the local copy produced by the existing VCAA collector.
            base=ROOT.parent/"school_data_sources"/"academic_results"/"vic"
            files.extend(p for p in base.glob("*/*.xlsx") if not p.is_symlink() and p.resolve()==p)
        for path in files or [None]:
            bid=None
            source=path.name if path else "CRM · "+state
            try:
                if not path:
                    status,detail="Pending","尚无授权来源文件"
                else:
                    if path.resolve()!=path or path.is_symlink() or not path.is_file() or path.stat().st_size>12000000:
                        raise ValueError("文件不安全")
                    data=path.read_bytes()
                    source,data=normalize(c,state,path,data)
                    if any(r.get("state")!=state for r in parse(source,data)):
                        raise ValueError("州别不符")
                    bid,report=stage(c,source,data,"collector")
                    status,detail="Checked","批次已存在" if any(r[-1]=="批次已存在" for r in report) else str(len(report))
            except Exception as e:
                status,detail="Failed",str(e)[:200]
            with c:
                c.execute("insert into runs values(NULL,?,?,?,?,?,?,?)",
                          (source,state,now(),next_due(today).isoformat(),status,detail,bid))

    poll(c,next_due(today),force)
    consume_schools(c, ROOT)
    from .official import consume as consume_official, channel_report
    consume_official(c, ROOT)
    channel_report(c, ROOT)


if __name__=="__main__":
    import sys
    with closing(connect(True)) as c:
        if "start-cycle" in sys.argv:
            from .increment import checkpoint
            from .official_fetch import write_json
            write_json(ROOT/"cycle-start.json",checkpoint(c))
            # Recover receipts if a previous run stopped before offline intake.
            from .bridge import consume
            from .school_import import consume as consume_schools
            from .official import consume as consume_official
            consume(c)
            consume_schools(c, ROOT)
            consume_official(c, ROOT)
            from .increment import write_priorities
            write_priorities(c,ROOT,date.today())
            sys.exit()
        if "finish-cycle" in sys.argv:
            from .increment import summarize
            before=json.loads((ROOT/"cycle-start.json").read_bytes())
            check(c,True)
            print(json.dumps(summarize(c,before,ROOT),ensure_ascii=False))
            sys.exit()
        if "initial" in sys.argv:
            initial(c)
        while True:
            check(c,"force" in sys.argv)
            if "watch" not in sys.argv:
                break
            time.sleep(3600)

