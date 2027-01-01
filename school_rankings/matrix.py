"""Versioned parsing for annual public tables. Never infer a rank from row order."""
import hashlib
import re
import unicodedata
from collections import defaultdict
from lxml import html

SOURCE="Matrix Education"
HOST="https://www.matrix.edu.au/"


def address(state,year):
    if state=="NSW":
        return HOST+f"{year}-high-school-rankings/"
    if state=="VIC":
        prefix="beginners-guide-vce-high-school-rankings/" if year>=2026 else ""
        return HOST+prefix+f"{year}-high-school-vce-rankings/"
    raise ValueError("不支持该州的排名口径")


def key(name):
    return re.sub(r"[’'‘.,–—\s-]+","",unicodedata.normalize("NFKC",name).casefold())


def identity(c,state):
    index=defaultdict(list)
    for s in c.execute("select * from directory where state=?",(state,)):
        index[key(s["name"])].append(s)
    return index


def extract(c,state,year,data):
    url=address(state,year)
    doc=html.fromstring(data.decode("utf-8-sig"))
    tables=[]
    for t in doc.xpath("//table"):
        rows=[[" ".join(cell.text_content().split()) for cell in tr.xpath("./th|./td")] for tr in t.xpath(".//tr")]
        if rows and len(rows[0])>=5 and rows[0][1].split(" ")[0]==str(year):
            tables.append(rows)
    if len(tables)!=1:
        raise ValueError("缺少唯一的年度排名表")
    header,*rows=tables[0]
    vic=state=="VIC"
    if len(rows)!=(100 if vic else 150) or any(len(row)!=len(header) for row in rows):
        raise ValueError("来源结构或覆盖数量变化，请核查")
    if vic and not any("40" in x for x in header) or not vic and "success rate" not in header[4].lower():
        raise ValueError("排名指标已变化")
    schools=identity(c,state)
    digest=hashlib.sha256(data).hexdigest()
    scope="VCE · 40+ 占比" if vic else "HSC · Band 6 / E4 占比"
    for line,row in enumerate(rows,2):
        name=row[0]
        if not name or name.casefold()=="undisclosed":
            continue
        # The 2026 HSC legend marks IB participation with a trailing star.
        ib=state=="NSW" and year==2026 and name.endswith(" *")
        hits=schools[key(name[:-2] if ib else name)]
        base=dict(original_name=name,name=name,state=state,year=year,source=SOURCE,kind="third_party_rank",
                  scope=scope,url=url,evidence=digest,line=line,listed_rows=len(rows),edition="complete")
        if ib:
            base["note"]="另有 IB 学生，本表仅限 HSC"
        if len(hits)==1:
            s=hits[0]
            base.update(school_id=s["id"],acara=s["acara"] or "",name=s["name"])
        else:
            base["hold"]="校名或校区待匹配"
        if not vic and re.fullmatch(r"\d+(\.\d+)?",row[4]):
            exams=int(row[6].replace(",",""))
            high=int(row[7].replace(",",""))
            if not exams or abs(100*high/exams-float(row[4]))>0.055:
                base["hold"]="成功率与原始分子分母不符"
            yield dict(base,metric="HSC Success Rate",value=row[4],exams=exams,high=high)
        if row[1].isdigit() and int(row[1])>0:
            yield dict(base,metric="rank",value=int(row[1]))

