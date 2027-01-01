"""Adapters consume licensed exports. They never initiate network requests from CRM."""
from datetime import date
from pathlib import Path
from hashlib import sha256
import json
import io
import zipfile
from . import ROOT,parse,match,norm


def archive_source(data):
    folder=ROOT/"evidence"
    folder.mkdir(exist_ok=True)
    digest=sha256(data).hexdigest()
    target=folder/digest
    if not target.exists():
        with target.open("xb") as stream:
            stream.write(data)
    if target.is_symlink() or sha256(target.read_bytes()).hexdigest()!=digest:
        raise ValueError("证据文件不一致")
    return digest


def normalize(c,state,path,data):
    from .intake import workbook
    digest=archive_source(data)
    if state=="VIC" and path.suffix.lower()==".xlsx" and ("SSCAI" in path.stem.upper() or "SENIORSECONDARYCOMPLETION" in path.stem.upper().replace("_","").replace("-","")):
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            if sum(x.file_size for x in z.infolist())>40000000:
                raise ValueError("工作簿过大")
        rows=list(workbook(data,""))
        for r in rows:
            sid=match(c,r)
            s=c.execute("select suburb from directory where id=?",(sid,)).fetchone()
            if not s or norm(s[0] or "")!=norm(r["locality"]):
                r["hold"]="需核对学校或校区"
    elif path.suffix.lower()==".html" and path.stem.startswith("BetterEducation-"):
        from .trend import trends, YEAR12_COMPARE_URLS, YEAR12_RANKING_SYSTEMS
        sid=int(path.stem.split("-")[1])
        school=c.execute("select * from directory where id=? and state=?",(sid,state)).fetchone()
        if not school or state not in YEAR12_COMPARE_URLS:
            raise ValueError("学校或州别不符")
        url=YEAR12_COMPARE_URLS[state]
        parsed=trends(data.decode("utf-8-sig"),date.today().year)
        rows=[dict(school_id=sid,state=state,name=r["source_school_name"],year=r["data_year"],source="Better Education",
            kind="third_party_rank",scope=YEAR12_RANKING_SYSTEMS[state]+" · Compare/Trend",url=url,
            metric="rank",value=r["bettereducation_rank"],hold="" if r["source_school_name"] else "需核对来源学校")
            for r in parsed]
    elif state=="NSW" and path.stem.startswith("NESA-") and path.suffix==".json":
        doc=json.loads(data)
        year=int(doc["year"])
        if (not doc["source"].startswith("https://www.nsw.gov.au/") or not doc["source"].endswith("/"+str(year))
                or doc["aggregation"]!="main_school_name.keyword"
                or doc.get("metric")!="NSW HSC Distinguished Achievers entries"):
            raise ValueError("NESA 年份或口径冲突")
        rows=[dict(state=state,year=year,source="NESA",kind="official",name=r["name"],url=doc["source"],
            value=r["entries"],metric="HSC Distinguished Achievers",scope="HSC · main school") for r in doc["rows"]]
    else:
        return path.name,data
    if not rows:
        raise ValueError("未识别到成绩列")
    for r in rows:
        r["evidence"]=digest
    return path.name+".json",json.dumps(rows,ensure_ascii=False).encode()

