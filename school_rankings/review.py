"""Admin-only review. A registration is separate from enrolment and publication."""
from collections import defaultdict
from datetime import date
from .registration import registry

JUNIOR = {
    501: ("Penshurst Campus", "https://grc.schools.nsw.gov.au/content/dam/doe/sws/schools/g/grc/documents/GRC_SIP_2022-2026.pdf"),
    270: ("Hurstville Campus", "https://grc.schools.nsw.gov.au/content/dam/doe/sws/schools/g/grc/documents/GRC_SIP_2022-2026.pdf"),
    272: ("Peakhurst Campus", "https://grc.schools.nsw.gov.au/content/dam/doe/sws/schools/g/grc/documents/GRC_SIP_2022-2026.pdf"),
    248: ("Wallsend Junior Campus", "https://callaghan-c.schools.nsw.gov.au/about-us"),
    249: ("Waratah Junior Campus", "https://callaghan-c.schools.nsw.gov.au/about-us"),
    325: ("Balmain Campus", "https://balmain-h.schools.nsw.gov.au/college-programs/about-our-college"),
}
IDENTITY = {
    873:"管理机构，需确认具体学校",874:"管理机构，需确认具体学校",921:"管理机构，需确认具体学校",
    378:"与目录 409 同区同邮编，待核校名与沿革",408:"与目录 377 同区同邮编，待核校名与沿革",
}


def academic(metric):
    return metric not in {"Cohort", "rank", "ATAR participation"} and not metric.endswith((" awards", " completion"))


def assess(school, records, year):
    sid = school["id"]
    if sid in JUNIOR and school["state"] == "NSW" and school["name"].endswith(JUNIOR[sid][0]):
        return "不适用", "7–10 年级校区，不移用高中校区的成绩", JUNIOR[sid][1]
    if sid in IDENTITY:
        return "待核身份", IDENTITY[sid], ""
    scores = [f for f in records if academic(f["metric"]) and f["year"] <= year]
    if scores:
        latest = max(scores, key=lambda x:x["year"])
        if latest["year"] == year:
            return "当届有成绩", "只复核来源变更", latest["url"]
        return "仅有往届成绩", f'最近 {latest["year"]} 年，等待核实新届别', latest["url"]
    if records:
        return "缺学术成绩", "仅有名次、获证或人数等背景数据", records[0]["url"]
    return "缺少记录", "暂未取得可验证的校级数据", ""


def gaps(c, rows, year, root):
    schools = list(c.execute("select * from directory order by state,name,id"))
    stamp, registrations = registry(schools, root)
    pool = defaultdict(list)
    for f in rows:
        if f["year"] <= year:
            pool[f["school"]].append(f)
    output = []
    for school in schools:
        sid = school["id"]
        reg, sites = registrations.get(sid, ("未核验", []))
        verified = reg == "已核对"
        status, reason, link = assess(school, pool[sid], year)
        if reg == "保留隔离或范围外" and status in ("缺学术成绩","缺少记录"):
            status, reason = "保留核查", "不自动合并隔离范围或机构"
        scores = [r for r in pool[sid] if academic(r["metric"])]
        newest = max((r["year"] for r in scores), default=None)
        priority = (0 if verified else 1 if school["international"]==1 else 2 if sid>0 else 3)
        evidence = sites if verified else []
        output.append([priority,school["state"],sid,school["name"],reg,stamp,
                       evidence[0]["provider"] if evidence else "",
                       " / ".join(sorted({x["course"] for x in evidence})),
                       " / ".join(",".join(map(str,x["rows"])) for x in evidence),
                       year,status,reason,newest or "",
                       "、".join(sorted({r["metric"] for r in scores if r["year"]==newest})),
                       link])
    output.sort(key=lambda r:(r[0],r[10]=="当届有成绩",r[1],r[3]))
    return [["核查顺序","州","目录编号","学校","CRICOS 高中课程","注册快照","机构号","课程号",
             "机构、课程、地点、课程地点行号","核查年度","缺口分类","说明","最近成绩年度","最近年度指标","核查链接"],*output]
