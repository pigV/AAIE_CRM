"""Generate review-only CSVs and a source register under the isolated staging root."""
from contextlib import closing
from collections import Counter
import csv,json,hashlib
from . import ROOT,STATES,connect


def write_csv(name,headers,rows):
    with (ROOT/name).open("w",encoding="utf-8-sig",newline="") as f:
        out=csv.writer(f)
        out.writerow(headers)
        for row in rows:
            out.writerow(["'"+x if isinstance(x,str) and x.lstrip().startswith(("=","+","-","@")) else x for x in row])


def export(c):
    c.execute("begin")
    try:
        schools={s["id"]:s for s in c.execute("select * from directory")}
        facts=list(c.execute("""select f.*,b.filename,b.status,b.digest,s.kind from facts f
            join batches b on f.batch=b.id left join sources s on f.source=s.name order by f.id"""))
        released={x[0] for x in c.execute("select id from visible")}
    finally:
        c.rollback()
    register=set()
    coverage=[]
    allrows=[]
    for f in facts:
        raw=json.loads(f["raw"])
        source=raw.get("source")
        yr=f["year"] or raw.get("year")
        school=schools.get(f["school"],{})
        name=school["name"] if school else raw.get("name") or raw.get("original_name")
        issue="PNO · 不作为名次" if raw.get("value")=="PNO" else f["issue"]
        register.add((f["state"],str(yr),source or "",raw.get("kind",""),f["url"] or "",f["batch"],f["digest"]))
        allrows.append([f["batch"],f["id"],f["state"],yr,f["school"],name,raw.get("acara"),f["metric"],
                        raw.get("value"),f["unit"],f["scope"],source,f["url"],raw.get("evidence"),
                        f["retrieved"],f["edition"],f["status"],issue])
    headers=["批次","行号","州","年度","学校ID","学校名称","ACARA","指标","原始值","单位","统计范围","来源","网址","证据","获取时间","版本","状态","异常"]
    write_csv("全部待核记录.csv",headers,allrows)
    write_csv("异常清单.csv",headers,(r for r in allrows if r[-1]))
    write_csv("来源清单.csv",["州","年度","来源","类别","网址","批次","批次 SHA256"],sorted(register))
    for state in STATES:
        total=sum(s["state"]==state for s in schools.values())
        for year in sorted({2024,2025,2026}|{int(x[3]) for x in allrows if str(x[3]).isdigit() and len(str(x[3]))==4}):
            subset=[r for r in allrows if r[2]==state and str(r[3])==str(year)]
            ok=[r for r in subset if not r[-1] and r[-2] not in ("Rejected","Reverted")]
            a,b=[len({r[4] for r in ok if (r[7]=="rank")==isrank}) for isrank in (True,False)]
            coverage.append([state,year,total,a,b,len(ok),sum(bool(r[-1]) for r in subset),sum(r[1] in released for r in subset),
                            "待审核" if ok else "待匹配" if subset else "Pending" if year>=2026 else "Data Unavailable"])
    write_csv("覆盖情况.csv",["州","年度","目录学校","有排名学校","有成绩学校","可预览行","隔离行","已发布行","状态"],coverage)
    print(len(allrows),len(schools),len(released),len(coverage))
    manifest=[]
    for path in sorted(ROOT.glob("*.csv")):
        manifest.append(hashlib.sha256(path.read_bytes()).hexdigest()+"  "+path.name)
    (ROOT/"checksums.txt").write_text("\n".join(manifest)+"\n")


if __name__=="__main__":
    with closing(connect()) as db:
        export(db)

