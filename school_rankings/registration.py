"""Offline matching against the government CRICOS provider export. Never infer enrolment."""
from collections import defaultdict
from hashlib import sha256
from pathlib import Path
import io
import json
import re
from datetime import date

from . import ROOT
from .official_fetch import write_json


def canonical(value):
    text = (value or "").casefold().replace("&", " and ")
    text = re.sub(r"\b(limited|ltd|incorporated|inc)\b\.?", " ", text)
    return re.sub("[^a-z0-9]", "", text)


def match_sites(directory, sites):
    index = defaultdict(list)
    for site in sites:
        if (site["expired"] == "No" and site["state"] and site["city"] and site["postcode"]
                and site["site"] and site["provider"] and site["course"]):
            index[site["state"], canonical(site["site"])].append(site)
    results = {}
    for school in directory:
        name, sid = school["name"], school["id"]
        # Scope applies to institutions, not words in the names of secondary schools.
        held = canonical(name) in {"stjosephscollege","saintjosephscollege","carlingford"}
        tertiary = (re.search(r"\buniversity\b",name,re.I)
                    and not re.search(r"\b(high school|secondary college|senior college)\b",name,re.I))
        if held or tertiary or re.search(r"\btafe\b|community education",name,re.I):
            results[sid] = ("保留隔离或范围外", [])
            continue
        candidates = index[school["state"], canonical(name)]
        exact = [x for x in candidates if canonical(school["suburb"]) == canonical(x["city"])
                 and str(school["postcode"]) == x["postcode"]]
        if len({(x["provider"], x["rows"][2]) for x in exact}) == 1:
            results[sid] = ("已核对", exact)
        else:
            results[sid] = ("待核校区" if candidates else "未精确匹配", candidates)
    return results


def prepare(path, digest, as_of, source, root=ROOT):
    """Extract only non-expired senior secondary courses with a unique teaching location."""
    import openpyxl
    from datetime import datetime
    import zipfile
    if not re.fullmatch(r"https://data.gov.au/data/dataset/[a-f0-9-]+/resource/[a-f0-9-]+/download/[a-zA-Z0-9_.-]+\.xlsx", source):
        raise ValueError("无效的政府公开来源")
    path = Path(path)
    if path.resolve() != path or not path.is_relative_to(root) or path.stat().st_size > 12000000:
        raise ValueError("需使用隔离目录内的原件")
    data = path.read_bytes()
    if sha256(data).hexdigest() != digest:
        raise ValueError("原件摘要错误")
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        if sum(i.file_size for i in archive.infolist()) > 180000000:
            raise ValueError("工作簿超出大小限制")
    book = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    try:
        stamp = datetime.strptime(book["Purpose Statement"]["A3"].value.strip(),
                                  "Date generated: %d/%m/%Y").date()
        if stamp.isoformat() != as_of or stamp > date.today():
            raise ValueError("注册表日期不符")
        def rows(title, expected):
            sheet = book[title]
            heads = next(sheet.iter_rows(min_row=3, max_row=3, values_only=True))
            if any(heads[k] != v for k,v in expected.items()):
                raise ValueError("注册表列变化 " + title)
            for i,r in enumerate(sheet.iter_rows(min_row=4, values_only=True),4):
                if r[0]:
                    yield i,r
        providers = {r[0]:(i,r[2]) for i,r in rows("Institutions", {0:"CRICOS Provider Code",2:"Institution Name"})}
        courses = {}
        for i,r in rows("Courses", {0:"CRICOS Provider Code",2:"CRICOS Course Code",12:"Course Level",23:"Expired"}):
            if r[12] == "Senior Secondary Certificate of Education" and r[23] == "No":
                if (r[0],r[2]) in courses or providers[r[0]][1] != r[1]:
                    raise ValueError("重复或不一致的课程")
                courses[r[0],r[2]] = i,r[3]
        locations = defaultdict(list)
        for i,r in rows("Locations",{0:"CRICOS Provider Code",2:"Location Name",8:"City",9:"State",10:"Postcode"}):
            locations[r[0],r[1],r[2],r[8],r[9]].append((i,str(r[10] or "")))
        sites = []
        for i,r in rows("Course Locations",{0:"CRICOS Provider Code",2:"CRICOS Course Code",
                                             3:"Location Name",4:"Location City",5:"Location State"}):
            p,org,code,site,city,state = r
            if (p,code) not in courses:
                continue
            course,title = courses[p,code]
            loc = locations[p,org,site,city,state]
            if len(loc) != 1 or providers[p][1] != org:
                raise ValueError("课程与地点不唯一")
            row,postcode = loc[0]
            sites.append(dict(provider=p,institution=org,site=site,city=city,state=state,postcode=postcode,
                              course=code,title=title,expired="No",rows=[providers[p][0],course,row,i]))
    finally:
        book.close()
    if not sites:
        raise ValueError("没有可核验的高中课程")
    target = root / "cricos-sites.json"
    if target.exists() and json.loads(target.read_bytes())["date"] > as_of:
        raise ValueError("不回退注册表版本")
    write_json(target, dict(date=as_of, sha256=digest, source=source, sites=sites))
    return len(sites)


def registry(directory, root=ROOT):
    path = root / "cricos-sites.json"
    if not path.exists():
        return "", {}
    if path.resolve() != path or path.stat().st_size > 3000000:
        raise ValueError("注册表索引无效")
    payload = json.loads(path.read_bytes())
    return date.fromisoformat(payload["date"]).isoformat(), match_sites(directory,payload["sites"])
