"""Separate, opt-in staging ledger. No CRM write connection is accepted."""
from contextlib import closing
from datetime import datetime, timezone, date
from pathlib import Path
from urllib.parse import urlsplit
import csv, hashlib, io, json, math, re, sqlite3, zipfile

ROOT = Path(__file__).resolve().parents[1] / "STAGING_DATA" / "rankings"
STATES = "VIC NSW QLD SA WA TAS ACT NT".split()
KINDS = ("official", "school", "third_party_rank", "third_party_results")
UNITS = {"rank":"位", "Median Study Score":"分", "Study Score 40+":"%",
         "HSC Success Rate":"%", "Band 6":"项", "E4":"项", "HSC Distinguished Achievers":"条",
         "VCE completion":"%", "Median ATAR":"分", "Highest ATAR":"分", "Average ATAR":"分",
         "ATAR participation":"%",
         "Perfect scores":"项","Cohort":"人"}
for threshold in (80,90,95,98,99):
    for op in ("≥", ">"):
        for unit in ("%","人"):
            UNITS[f"ATAR {op}{threshold}{unit}"] = unit
for name in ("QCE","SACE","WACE","TCE","BSSS","NTCET"):
    UNITS[name+" completion"] = "%"
    UNITS[name+" awards"] = "人"
    UNITS[name+" results"] = "分"


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def location():
    from staging_environment import ACTIVE, canonical
    if not ACTIVE or ACTIVE.root != ROOT.parent or getattr(ACTIVE,"mode","staging") != "staging":
        raise PermissionError("仅限隔离环境")
    return canonical(ROOT/"ledger.db")


def enabled():
    try:
        from .snapshot import target, resolve
        published = target()
        if published:
            resolve(*published)
            return True
        if not (ROOT/"enabled").is_file():
            return False
        return location().is_file()
    except (OSError, RuntimeError, ValueError, TypeError, sqlite3.Error, KeyError, OverflowError):
        return False


def connect(write=False):
    from .snapshot import target, open_snapshot
    published = target()
    if published:
        if write:
            raise PermissionError("排名快照只读")
        return open_snapshot(published)
    c = sqlite3.connect(location().as_uri()+("?mode=rw" if write else "?mode=ro"),uri=True,timeout=8)
    c.row_factory=sqlite3.Row
    c.execute("PRAGMA foreign_keys=ON")
    if c.execute("PRAGMA user_version").fetchone()[0]!=1:
        c.close()
        raise ValueError("版本不符")
    return c


def migrate(c):
    if c.execute("PRAGMA user_version").fetchone()[0] not in (0,1):
        raise ValueError("不支持该版本")
    c.executescript(Path(__file__).with_name("001.sql").read_text())


def install():
    path=location()
    path.parent.mkdir(exist_ok=True)
    with closing(sqlite3.connect(path)) as c:
        migrate(c)


def archive():
    path=location()
    if (ROOT/"enabled").exists():
        raise ValueError("请先停用并停止开发服务")
    with closing(connect(True)) as c:
        c.execute("BEGIN EXCLUSIVE")
        if c.execute("pragma integrity_check").fetchone()[0]!="ok":
            raise ValueError("完整性检查失败")
    target=path.with_suffix("."+datetime.now().strftime("%Y%m%d%H%M%S%f")+".archive")
    path.rename(target)
    return target


def parse(name, data):
    if not data or len(data)>12_000_000:
        raise ValueError("文件为空或大于 12 MB")
    ext=Path(name).suffix.lower()
    if ext==".csv":
        rows=list(csv.DictReader(io.StringIO(data.decode("utf-8-sig"))))
    elif ext==".json":
        rows=json.loads(data)
        if isinstance(rows,dict):
            rows=rows.get("rows")
    elif ext==".xlsx":
        from openpyxl import load_workbook
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            if sum(x.file_size for x in z.infolist())>40000000:
                raise ValueError("工作簿过大")
        book=load_workbook(io.BytesIO(data),read_only=True,keep_links=False)
        try:
            values=book.active.values
            headers=next(values,())
            rows=[dict(zip(headers,r)) for r in values if any(r)]
        finally:
            book.close()
    else:
        raise ValueError("支持 CSV / XLSX / JSON")
    if not isinstance(rows,list) or not 0<len(rows)<=20000 or not all(isinstance(r,dict) for r in rows):
        raise ValueError("需要 1 至 20000 行记录")
    return [{str(k).strip():str(v if v is not None else "").strip() for k,v in r.items() if k} for r in rows]


def norm(x):
    return " ".join(x.casefold().split())


def match(c,r):
    state=r.get("state","")
    sid=r.get("school_id","")
    ac=r.get("acara","") or r.get("acara_school_id","")
    name=r.get("name","")
    if ac:
        rows=c.execute("SELECT * FROM directory WHERE acara=?",(ac,)).fetchall()
    elif sid:
        rows=c.execute("SELECT * FROM directory WHERE id=?",(sid,)).fetchall()
    else:
        rows=[s for s in c.execute("SELECT * FROM directory WHERE state=?",(state,))
              if norm(s["name"])==norm(name)]
    if len(rows)!=1:
        return None
    s=rows[0]
    if (s["state"]!=state or sid and str(s["id"])!=sid or name and norm(name)!=norm(s["name"])
        or r.get("postcode") and r["postcode"]!=s["postcode"]):
        return None
    return s["id"]


def validate(r):
    metric=r["metric"]
    val=float(r["value"].rstrip("%"))
    year=int(r["year"])
    total=int(r["total"]) if r.get("total") else None
    if not 1900<=year<=date.today().year+1 or r["state"] not in STATES or not r["scope"]:
        raise ValueError("年份、范围或州别无效")
    if not r["source"] or r["kind"] not in KINDS or (r.get("edition") or "complete") not in ("provisional","complete","corrected"):
        raise ValueError("来源或版本不明")
    if r.get("url") and (urlsplit(r["url"]).scheme not in ("https","http") or not urlsplit(r["url"]).hostname):
        raise ValueError("来源链接无效")
    if any(len(str(v))>4000 for v in r.values()):
        raise ValueError("字段过长")
    if not r.get("url") and not r.get("evidence"):
        raise ValueError("需要来源链接或证据编号")
    if metric not in UNITS or (r.get("unit") or UNITS[metric])!=UNITS[metric]:
        raise ValueError("指标或单位不匹配")
    unit=UNITS[metric]
    if (unit!="%" and "%" in r["value"] or total and total>100000000 or val>100000000 or not math.isfinite(val) or val<0 or total is not None and total<1
        or unit in ("位","人","项","条") and (not val.is_integer() or "%" in r["value"])
        or unit=="%" and val>100 or metric=="rank" and (val<1 or total and val>total)
        or metric=="Median Study Score" and val>50 or metric.endswith("ATAR") and val>99.95):
        raise ValueError("数值或覆盖数无效")
    return val,year,total


def live(c,keys):
    return c.execute("""select * from visible where school=? and year=? and metric=? and scope=? and source=?""",keys).fetchone()


def stage(c, name, data, actor, dry=False):
    rows=parse(name,data)
    digest=hashlib.sha256(data).hexdigest()
    if dry:
        with closing(sqlite3.connect(":memory:")) as tmp:
            tmp.row_factory=sqlite3.Row
            c.backup(tmp)
            return stage(tmp,name,data,actor)
    c.execute("BEGIN IMMEDIATE")
    try:
        prior=c.execute("select id from batches where digest=?",(digest,)).fetchone()
        if prior:
            details=[]
            for i,f in enumerate(c.execute("""select f.*,p.value old from facts f left join facts p on p.id=f.previous
                                               where f.batch=? order by f.id""",(prior[0],)),1):
                details.append([i,f["school"],json.loads(f["raw"]).get("name"),f["year"],f["metric"],f["scope"],
                                f["source"],f["old"],f["value"],f["issue"] or "批次已存在"])
            return prior[0],details
        stamp=now()
        bid=c.execute("insert into batches(digest,filename,raw,created,actor,status) values(?,?,?,?,?,'Pending')",
                      (digest,name,data,stamp,actor)).lastrowid
        report=[]
        seen={}
        for i,r in enumerate(rows,1):
            sid=match(c,r)
            reason=r.get("hold") or ("" if sid else "学校未唯一匹配")
            if reason:
                sid=None
            value=year=total=old=None
            metric,scope,source=[r.get(k,"") for k in ("metric","scope","source")]
            try:
                value,year,total=validate(r)
                c.execute("insert or ignore into sources values(?,?)",(source,r["kind"]))
                if c.execute("select kind from sources where name=?",(source,)).fetchone()[0]!=r["kind"]:
                    raise ValueError("来源分类冲突")
            except (KeyError,ValueError,OverflowError) as error:
                reason="未公开 PNO" if r.get("value")=="PNO" else "无效 "+str(error)
                source=None
                value=total=None
                year=int(r["year"]) if re.fullmatch(r"[12][0-9]{3}",r.get("year","")) else None
            edition=(r.get("edition") or "complete")
            keys=(sid,year,metric,scope,source)
            if not reason:
                old=live(c,keys)
                if keys in seen:
                    reason="批内重复或冲突"
                    c.execute("update facts set issue=? where id=?",(reason,seen[keys]))
                elif old and (value,total,edition)==(old["value"],old["total"],old["edition"]):
                    reason="未变化"
                elif c.execute("""select 1 from facts f join batches b on b.id=f.batch
                     where f.school=? and f.year=? and f.metric=? and f.scope=? and f.source=?
                     and f.value=? and f.edition=? and f.total is ? and f.issue='' and f.batch<>?
                     and b.status in ('Pending','Approved')""",(*keys,value,edition,total,bid)).fetchone():
                    reason="未变化"
                elif c.execute("""select 1 from facts f join batches b on b.id=f.batch
                    where f.school=? and f.year=? and f.metric=? and f.scope=? and f.source<>?
                    and f.value<>? and b.status in ('Pending','Approved','Released')
                    and (b.status!='Released' or f.id in (select id from visible))
                    and f.issue in ('','来源冲突') limit 1""",(*keys,value)).fetchone():
                    reason="来源冲突"
            fid=c.execute("""insert into facts(batch,school,year,state,metric,unit,scope,source,url,published,retrieved,total,
                value,edition,version,previous,raw,issue,verification,created) values(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (bid,sid,year,r.get("state"),metric,UNITS.get(metric),scope,source,r.get("url",""),r.get("published",""),
                 r.get("retrieved") or stamp,total,value,edition,old["version"]+1 if old else 1,old["id"] if old else None,
                 json.dumps(r,ensure_ascii=False),reason,"Pending",stamp)).lastrowid
            seen.setdefault(keys,fid)
            report.append([i,sid,r.get("name"),year,metric,scope,source,old["value"] if old else None,value,reason or ("更正" if old else "新增")])
        for row,issue in zip(report,c.execute("select issue from facts where batch=? order by id",(bid,))):
            if issue[0]:
                row[-1]=issue[0]
        if report and all(r[-1]=="未变化" for r in report):
            return None,report
        if not dry:
            c.execute("insert into events values(NULL,?,?,?,?,?)",(bid,stamp,actor,"Pending",digest))
            c.commit()
        return bid,report
    finally:
        if c.in_transaction:
            c.rollback()


def transition(c,bid,action,actor,reason):
    flow={"Approved":"Pending","Released":"Approved","Rejected":("Pending","Approved"),
          "Reverted":"Released","Pending":"Rejected"}
    with c:
        c.execute("BEGIN IMMEDIATE")
        b=c.execute("select status from batches where id=?",(bid,)).fetchone()
        if not b or action not in flow or b[0] not in flow[action] or not reason.strip():
            raise ValueError("状态已变更或缺少审核说明")
        if action in ("Approved","Released"):
            if c.execute("select count(*) from facts where batch=? and issue='' ",(bid,)).fetchone()[0]==0:
                raise ValueError("没有可用记录")
            for f in c.execute("select * from facts where batch=? and issue!='未变化'",(bid,)):
                if f["issue"]:
                    raise ValueError("请先处理异常记录")
                from .readiness import hold_reason
                reason_to_hold = hold_reason(c, f)
                if reason_to_hold:
                    raise ValueError("暂不可审核或发布：" + reason_to_hold)
                old=live(c,tuple(f[k] for k in ("school","year","metric","scope","source")))
                if (old["id"] if old else None)!=f["previous"]:
                    raise ValueError("基线已改变，请重新处理")
            c.execute("update facts set verification='Verified' where batch=? and issue='' ",(bid,))
        if action=="Reverted" and c.execute("""select 1 from facts n join batches b on b.id=n.batch
                join facts p on p.id=n.previous where p.batch=? and b.status='Released' and n.issue=''""",(bid,)).fetchone():
            raise ValueError("请先回滚后续版本")
        c.execute("update batches set status=? where id=?",(action,bid))
        c.execute("insert into events values(NULL,?,?,?,?,?)",(bid,now(),actor,action,reason))

def reprocess(c,bid,actor,reason):
    """Re-evaluate a rejected import against the current directory, preserving the old evidence."""
    original=c.execute("select * from batches where id=? and status='Rejected'",(bid,)).fetchone()
    if not original or not reason.strip():
        raise ValueError("请先拒绝旧批次并填写原因")
    rows=parse(original["filename"],original["raw"])
    raw=json.dumps(dict(parent=bid,rows=rows),ensure_ascii=False,sort_keys=True).encode()
    new,report=stage(c,"retry-"+str(bid)+".json",raw,actor)
    if new and not any(r[-1]=="批次已存在" for r in report):
        with c:
            c.execute("insert into events values(NULL,?,?,?,?,?)",(new,now(),actor,"重新处理 #"+str(bid),reason))
    return new


def confirmed_median(r):
    return (r["metric"] == "Median ATAR" and r["kind"] == "school"
            and (r["scope"] or "").endswith(" · 已确认") and r["edition"] == "corrected")


def confirmed_rows(c, rows):
    """Only separate corrected medians paired with a held alternative."""
    from .readiness import hold_reason
    def key(r):
        return r["school"], r["year"], r["metric"], r["scope"].rsplit(" · ", 1)[0]
    held = {key(r) for r in rows if (r["scope"] or "").endswith(" · 其他来源")}
    return [r for r in rows if not r["issue"] and confirmed_median(r)
            and key(r) in held and not hold_reason(c, r)]


def split_confirmed(c, bid, actor, reason):
    """Keep both sources pending. Preserve row IDs, original file and review history."""
    with c:
        c.execute("begin immediate")
        if not reason.strip() or not c.execute(
                "select 1 from batches where id=? and status='Pending'", (bid,)).fetchone():
            raise ValueError("批次已改变或缺少说明")
        rows = list(c.execute("""select f.*,s.kind from facts f left join sources s
            on s.name=f.source where f.batch=? order by f.id""", (bid,)))
        chosen = confirmed_rows(c, rows)
        if not chosen:
            raise ValueError("没有可单独送审的已确认值")
        data = json.dumps(dict(parent=bid, rows=[json.loads(r["raw"]) for r in chosen]),
                          ensure_ascii=False).encode()
        child = c.execute("""insert into batches(digest,filename,raw,created,actor,status)
            values(?,?,?,?,?,'Pending')""", (hashlib.sha256(data).hexdigest(),
            f"confirmed-{bid}.json", data, now(), actor)).lastrowid
        c.executemany("update facts set batch=? where id=? and batch=?",
                      [(child, r["id"], bid) for r in chosen])
        for target, action in ((bid, f"已确认值单独送审 #{child}"), (child, f"来自 #{bid}")):
            c.execute("insert into events values(NULL,?,?,?,?,?)", (target, now(), actor, action, reason))
        return child


def split_valid(c,bid,actor,reason):
    """Separate rows needing manual review from the verifiable part without dropping any evidence."""
    with c:
        c.execute("begin immediate")
        if not reason.strip() or not c.execute("select 1 from batches where id=? and status='Pending'",(bid,)).fetchone():
            raise ValueError("批次已改变或缺少说明")
        valid=list(c.execute("select id,raw from facts where batch=? and issue=''",(bid,)))
        if not valid or not c.execute("select 1 from facts where batch=? and issue!=''",(bid,)).fetchone():
            raise ValueError("仅可拆分部分异常的批次")
        data=json.dumps(dict(parent=bid,rows=[json.loads(r["raw"]) for r in valid]),ensure_ascii=False).encode()
        new=c.execute("insert into batches values(NULL,?,?,?,?,?,'Pending')",
            (hashlib.sha256(data).hexdigest(),"validated-"+str(bid)+".json",data,now(),actor)).lastrowid
        c.execute("""insert into facts(batch,school,year,state,metric,unit,scope,source,url,published,retrieved,total,value,
            edition,version,previous,raw,issue,verification,created) select ?,school,year,state,metric,unit,scope,source,url,
            published,retrieved,total,value,edition,version,previous,raw,issue,verification,created from facts
            where batch=? and issue=''""",(new,bid))
        c.execute("update batches set status='Rejected' where id=?",(bid,))
        for target,label in ((bid,"拆分至 #"+str(new)),(new,"来自 #"+str(bid))):
            c.execute("insert into events values(NULL,?,?,?,?,?)",(target,now(),actor,label,reason))
    return new

