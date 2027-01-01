"""Measure actual preview coverage changes independently of raw downloads."""
from collections import Counter
from datetime import date, datetime, timezone
import json

from .review import academic
from .official_fetch import write_json
from .views import read


def checkpoint(c):
    return [c.execute("select coalesce(max(id),0) from "+table).fetchone()[0]
            for table in ("facts","runs")]


def summarize(c, before, root, today=None):
    today = today or date.today()
    rows = read(c,True)
    ids = {x[0] for x in c.execute("select id from directory where id>0")}
    previous = [(school,yr) for school,yr,metric in c.execute("""
        select f.school,f.year,f.metric from facts f join batches b on b.id=f.batch
        where f.id<=? and f.issue='' and b.status in ('Pending','Approved','Released')""",(before[0],))
        if academic(metric)]
    stats = {}
    for year in (0,*range(2024,today.year+1)):
        items = [r for r in rows if academic(r["metric"]) and (not year or r["year"]==year)]
        schools = {r["school"] for r in items}
        first = schools - {sid for sid,yr in previous if not year or yr==year}
        stats[str(year) if year else "all"] = dict(
            new_academic=sum(r["id"]>before[0] for r in items),first_schools=len(first),
            first_crm=len(first & ids),crm_missing=len(ids-schools))
    counts = Counter(r[0] for r in c.execute("select status from runs where id>?",(before[1],)))
    result = dict(stamp=datetime.now(timezone.utc).isoformat(), years=stats,
                  new_rows=sum(r["id"]>before[0] for r in rows),checks=dict(counts))
    stats,_ = priorities(c,rows,root,today)
    if stats["as_of"]:
        result["cricos"] = stats
    dest = root / "increments"
    dest.mkdir(exist_ok=True)
    if dest.resolve()!=dest:
        raise ValueError("增量目录无效")
    write_json(dest / (result["stamp"].replace(":","-")+".json"),result)
    write_json(root / "latest-increment.json",result)
    return result


def priorities(c, rows, root, today):
    from .registration import registry
    from .cadence import active_year
    from .school_pages import SITES
    import re
    stamp, reg = registry(list(c.execute("select * from directory")),root)
    year = active_year(today)
    schools = {sid for sid,(status,_) in reg.items() if status=="已核对"}
    facts = [r for r in rows if r["year"]==year and r["school"] in schools and academic(r["metric"])]
    missing = schools - {r["school"] for r in facts}
    provisional = schools - missing - {r["school"] for r in facts if r["edition"]!="provisional"}
    keys = {}
    for key, (state,sid,*_) in SITES.items():
        if re.fullmatch(r"wa\d{4}",key):
            continue
        if sid in missing or key=="brisbane_results" and missing:
            keys[key]=0
        elif sid in provisional or key=="brisbane_results" and provisional:
            keys[key]=1
    stats = dict(as_of=stamp,year=year,verified=len(schools),missing=len(missing),
                 provisional_only=len(provisional),priority_sources=len(keys))
    return stats, dict(year=year,keys=keys)


def write_priorities(c, root, today):
    folder = root.parent/"public"
    if folder.resolve()!=folder:
        raise ValueError("采集目录无效")
    folder.mkdir(exist_ok=True)
    _, plan = priorities(c,read(c,True),root,today)
    write_json(folder/"school-priority.json",plan)
