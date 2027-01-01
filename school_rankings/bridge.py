"""Import an offline snapshot. No network, CRM writes or auto-release."""
from contextlib import closing
from hashlib import sha256
from pathlib import Path
from datetime import date
from collections import defaultdict
import json
from .cadence import reported_due
from . import ROOT,connect,stage,now
from .matrix import extract,address
from .intake import next_due


def accept(c,state,year,data):
    grouped=defaultdict(list)
    for row in extract(c,state,year,data):
        grouped["hold" if row.get("hold") else "matched"].append(row)
    if not grouped:
        raise ValueError("来源无有效指标")
    ids=[]
    for label,records in grouped.items():
        # Compare school facts rather than the page digest or the row position.
        filename=f"matrix-{state}-{year}-{label}.json"
        def values(row):
            ignored={"evidence","line"}
            if row.get("hold") and row.get("original_name"):
                # A new directory entry cannot resolve a source arithmetic error.
                ignored.update(("school_id","acara","name"))
            return {k:v for k,v in row.items() if k not in ignored}
        known={}
        for previous in c.execute("""select raw from batches where filename=?
                    and status in ('Pending','Approved','Released') order by id""",(filename,)):
            for item in json.loads(previous[0]):
                known[item["original_name"],item["metric"]]=values(item)
        records=[row for row in records
                 if known.get((row["original_name"],row["metric"]))!=values(row)]
        if not records:
            continue
        raw=json.dumps(records,sort_keys=True,ensure_ascii=False).encode()
        bid,report=stage(c,f"matrix-{state}-{year}-{label}.json",raw,"matrix-review")
        if bid:
            ids.append(bid)
    return ids


def refresh(c,manifest):
    folder=ROOT.parent/"public"
    for entry in manifest:
        state,year=entry["state"],entry["year"]
        url=address(state,year)
        bid=None
        if entry["url"]!=url:
            raise ValueError("来源地址不匹配")
        stamp=entry["stamp"]
        if c.execute("select 1 from runs where source=? and stamp=?",(url,stamp)).fetchone():
            continue
        try:
            if entry.get("error"):
                raise ValueError(entry["error"])
            digest=entry["sha256"]
            if len(digest)!=64 or any(ch not in "0123456789abcdef" for ch in digest):
                raise ValueError("证据摘要无效")
            path=folder/digest
            if path.resolve()!=path or path.stat().st_size>12000000:
                raise ValueError("证据路径无效")
            data=path.read_bytes()
            if sha256(data).hexdigest()!=digest:
                raise ValueError("来源校验失败")
            ids=accept(c,state,year,data)
            bid=ids[0] if ids else None
            status,detail="Checked","批次 "+str(ids) if ids else "无实质变更"
        except (ValueError,OSError,IndexError,KeyError) as exc:
            status,detail="Failed",str(exc)[:180]
        with c:
            c.execute("insert into runs values(NULL,?,?,?,?,?,?,?)",
                      (url,state,stamp,reported_due(entry,next_due(date.today())),status,detail,bid))
        print(state,year,status,detail)


def consume(c):
    path=ROOT.parent/"public"/"matrix-receipt.json"
    if path.is_file() and path.resolve()==path:
        refresh(c,json.loads(path.read_text()))


if __name__=="__main__":
    with closing(connect(True)) as c:
        consume(c)

