"""Offline QCAA/BSSS validation. Only previously verified identities can be staged."""
from collections import defaultdict
from contextlib import closing
from datetime import date, datetime
from hashlib import sha256
import io
import json
import re
import sys
import zipfile

from lxml import html
from .cadence import reported_due, active_year
from . import ROOT, connect, stage, validate
from .official_fetch import BSSS, QCAA, LIMIT, files, school_url, write_json

SOURCES = {"QLD": "QCAA · Year 12 certification data by school",
           "ACT": "BSSS · Public Certification Data"}
ACTIVE = "b.status in ('Pending','Approved','Released') and f.issue=''"
Q_PATTERN = re.compile(re.escape(QCAA) + r"/results\?id=([a-f0-9-]+)&year=(\d{4})")
ACT_2025 = "ba900a6e98c0de77daad0b8661d8a01039b13c930ffb0cc00c897edb7082a74b"


def identities(c, state):
    # Only the verified baseline binds public identifiers to the isolated directory.
    keys = defaultdict(set)
    for row in c.execute("""select f.*, d.name from facts f join batches b on f.batch=b.id
            join directory d on d.id=f.school and d.state=f.state where """ + ACTIVE + """
            and f.state=? and f.source=? and f.year in (2024,2025)
            and f.metric in ('QCE awards','BSSS awards')""", (state, SOURCES[state])):
        if re.search(r"Joseph|Carlingford|TAFE|Community Education", row["name"], re.I):
            continue
        raw = json.loads(row["raw"])
        proof = raw.get("evidence", "")
        if state == "ACT":
            if row["year"] != 2025 or ACT_2025 not in proof:
                continue
            code = raw.get("home_school_code") or proof.split()[0]
            if re.fullmatch("[A-Z]{4}", code):
                keys[code].add((row["school"], row["name"], code))
        else:
            m = Q_PATTERN.fullmatch(row["url"])
            if not m or m[1] not in proof or int(m[2]) != row["year"]:
                continue
            name, sep, _ = proof.partition(" — " + m[2] + " |")
            if sep and name:
                keys[m[1]].add((row["school"], row["name"], name))
    unique = {k: next(iter(v)) for k,v in keys.items() if len(v)==1}
    reverse = defaultdict(set)
    for code, (sid, _, _) in unique.items():
        reverse[sid].add(code)
    return {k:v for k,v in unique.items() if len(reverse[v[0]]) == 1}


def prepare(c, folder, today, history):
    folder.mkdir(parents=True, exist_ok=True)
    if folder.resolve() != folder:
        raise ValueError("公开目录无效")
    ids = sorted(identities(c, "QLD"))
    # A separate rotation per cohort prevents one long backlog from starving the others.
    plan = []
    cohort = max(2024,active_year(today))
    if ids:
        start = today.toordinal() * 32 % len(ids)
        for i in range(min(32, len(ids))):
            plan.append([ids[(start+i) % len(ids)], cohort])
        prior = list(range(2024, cohort)) if history else []
        if prior and prior[0] >= 2024:
            pairs = [(uid, year) for uid in ids for year in prior]
            for i in range(min(16, len(pairs))):
                plan.append(pairs[(today.toordinal()*16+i) % len(pairs)])
    write_json(folder / "plan.json", plan)


def blob(folder, digest, limit=LIMIT):
    if not re.fullmatch("[0-9a-f]{64}", digest):
        raise ValueError("摘要无效")
    path = folder / digest
    if path.resolve()!=path or not path.is_file() or path.stat().st_size>limit:
        raise ValueError("原件路径或大小无效")
    data = path.read_bytes()
    if sha256(data).hexdigest()!=digest:
        raise ValueError("原件校验失败")
    return data


def qld(data, record, schools):
    uid, year = record["uid"], record["year"]
    if record["url"] != school_url(uid, year) or uid not in schools:
        raise ValueError("QCAA 学校或来源不匹配")
    school = schools[uid]
    text = data.decode("utf-8-sig")
    heading = f"{school[2]} — {year}"
    if text.lstrip().startswith("<"):
        dom = html.fromstring(text)
        if heading not in [" ".join(n.text_content().split()) for n in dom.xpath("//h1|//h2")]:
            raise ValueError("QCAA 页面校名不符")
        for node in dom.xpath("//script|//style|//noscript"):
            node.drop_tree()
        text = " ".join(dom.itertext())
    elif not text.startswith(heading+"\n"):
        raise ValueError("QCAA 校名不符")
    text = " ".join(text.split())
    if heading not in text or set(re.findall(r" — (20\d\d)\b", text)) != {str(year)}:
        raise ValueError("QCAA 标题与学校或届别不符")
    if not re.search(r"(?:^|\s)" + re.escape(heading) + r"(?:\s|$)", text):
        raise ValueError("QCAA 校名不符")
    def count(label):
        hits = re.findall(label + r"\s+([0-9]+) students?\b", text)
        if len(hits)!=1:
            raise ValueError("QCAA 人数缺失或不唯一")
        return int(hits[0])
    sep = count(r"Senior Education Profile \(SEP\)")
    qce = count(r"Queensland Certificate of Education QCE")
    if qce > sep:
        raise ValueError("QCE 人数大于 SEP")
    yield school, "Cohort", "QCE · QCAA · Senior Education Profile (SEP) 人数 · 其他来源", sep
    yield school, "QCE awards", "QCE · QCAA · 校级获证人数", qce


def act(data, record, schools):
    from openpyxl import load_workbook
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        if sum(f.file_size for f in archive.infolist()) > 40_000_000:
            raise ValueError("工作簿过大")
    if record["year"] != 2025 and record["sha256"] == ACT_2025:
        raise ValueError("2025 工作簿不能跨年使用")
    with closing(load_workbook(io.BytesIO(data), read_only=True, data_only=True, keep_links=False)) as book:
        # Codes can be reassigned. A matching name in this edition is mandatory.
        lines = (" ".join(str(x) for x in row if x) for row in
                 book["Data Dictionary"].iter_rows(max_row=12, max_col=12, values_only=True))
        dictionary = next((s for s in lines if "homeschoolcode" in s.lower() and " - " in s), "")
        names = defaultdict(set)
        for code, title in re.findall(r"([A-Z]{4}) - (.+?)\.(?=\s+[A-Z]{4} - |\s*$)",dictionary):
            names[code].add(title)
        def check_name(code):
            name = schools[code][1].replace("Girls' Grammar","Girls Grammar")
            if code=="LGNC" and name=="University of Canberra Senior Secondary College, Lake Ginninderra":
                name="UC SSC Lake Ginninderra"
            if names[code]!={name}:
                raise ValueError("BSSS 学校代码与当年校名不符 "+code)
        cert = book["Table 1 Cert Stats"].iter_rows(max_col=6, values_only=True)
        ast = book["Table 3 AST Stats"].iter_rows(max_col=2, values_only=True)
        if (next(cert, ()) != ("homeschoolcode","Sector","TES","Gender","Package","SSCTotal")
                or next(ast, ()) != ("HomeSchoolCode","SatASTTotal")):
            raise ValueError("BSSS 表头变化")
        seen = set()
        for code, _, tes, gender, package, value in cert:
            if code not in schools or gender!="All" or package!="Standard" or tes not in ("Yes","No"):
                continue
            check_name(code)
            if (code,tes) in seen or type(value)!=int or value<0:
                raise ValueError("BSSS 证书人数异常或重复")
            seen.add((code,tes))
            scope = f"ACT SSC · TES {tes} · Standard · All" + (" · 其他来源" if tes=="No" else "")
            yield schools[code], "BSSS awards", scope, value
        if not seen:
            raise ValueError("没有已核验的学校代码")
        for code, value in ast:
            if code not in schools:
                continue
            check_name(code)
            if (code,"AST") in seen or type(value)!=int or value<0:
                raise ValueError("AST 人数异常或重复")
            seen.add((code,"AST"))
            yield schools[code], "Cohort", "ACT · AST 实际应考人数 · 其他来源", value

def ingest(c, state, records, folder, index=None, archive=False):
    schools = identities(c, state)
    pinned = state=="ACT" and archive and index is None
    links = files(blob(folder, index, 2_000_000)) if state=="ACT" and not pinned else {}
    pending = {}
    for r in records:
        year = r["year"]
        if type(year)!=int or not 2024 <= year <= date.today().year:
            raise ValueError("届别无效")
        data = blob(folder, r["sha256"])
        if state=="ACT":
            if pinned:
                if (year, r["sha256"], r["url"]) != (2025, ACT_2025, "https://www.bsss.act.edu.au/__data/assets/excel_doc/0015/610512/2025_public_certification_data.xlsx"):
                    raise ValueError("缺少当期官方索引")
            elif not links.get(year) or links[year] != r["url"]:
                raise ValueError("BSSS 索引、年份、地址不符")
            if c.execute("select 1 from facts where source=? and year!=? and instr(raw,?)>0",
                         (SOURCES[state],year,r["sha256"])).fetchone():
                raise ValueError("请检查跨年复用的工作簿")
        values = act(data,r,schools) if state=="ACT" else qld(data,r,schools)
        for (sid,name,code),metric,scope,value in values:
            key = (sid,year,metric,scope,SOURCES[state])
            old = {x[0] for x in c.execute("""select f.value from facts f join batches b on f.batch=b.id
                where f.school=? and f.year=? and f.metric=? and f.scope=? and f.source=? and """+ACTIVE,key)}
            if old and old!={value} or key in pending and pending[key]["value"]!=str(value):
                raise ValueError(f"{name} {year} {metric} 数值冲突，保留原记录并待核 {r['sha256']}")
            if old:
                continue
            proof = (f"{code} — {year} | {r['uid']}" if state=="QLD" else code) + " | SHA256 " + r["sha256"]
            row = dict(school_id=str(sid), name=name, year=str(year), state=state, source=SOURCES[state],
                       scope=scope, metric=metric, value=str(value), kind="official", url=r["url"], evidence=proof)
            if state=="ACT":
                row["home_school_code"] = code
            validate(row)
            pending[key] = row
    if not pending:
        return None, 0
    rows = sorted(pending.values(),key=lambda row:(row["school_id"], row["year"],
                  not row["scope"].endswith(" · 其他来源"), row["metric"], row["scope"]))
    payload = json.dumps(rows,ensure_ascii=False,sort_keys=True).encode()
    bid, report = stage(c, f"official-{state}.json", payload, "official")
    if any(item[-1]!="新增" for item in report):
        raise ValueError("已有历史批次或待核记录，未自动重新发布")
    return bid,len(rows)


def consume(c, root=ROOT):
    # An independent, operator-approved public export can arrive even during a 403.
    # The network sandbox cannot read or write this inbox.
    for folder, archive in ((root.parent/"public"/"official",False),(root/"official-approved",True)):
        try:
            process(c, folder, archive)
        except (ValueError, OSError, KeyError, TypeError) as err:
            print("官方回执读取失败", str(err)[:160], flush=True)


def channel_report(c, root=ROOT):
    """Report the last recorded check per channel, never upgrade a blocked download."""
    from .school_pages import targets, SITES
    school_urls = {(SITES[key][0], f"{url} · {year}")
                   for key, year, url in targets(date.today(), True)}
    result = {}
    for state, home in (("ACT", BSSS), ("QLD", QCAA)):
        channels = {"official": None, "approved": None, "schools": []}
        # Keep acquisition timestamps (including old approved copies), not today's date.
        rows = c.execute("""select source,stamp,status,detail from runs
            where id in (select max(id) from runs where state=? group by source)
            order by source""", (state,))
        for source, stamp, status, detail in rows:
            entry = dict(source=source, stamp=stamp, status=status, detail=detail)
            if source == home + " · 官方采集":
                channels["official"] = entry
            elif source == home + " · 核准原件":
                channels["approved"] = entry
            elif (state, source) in school_urls:
                channels["schools"].append(entry)
        result[state] = channels
    if any(any(group.values()) for group in result.values()):
        root.mkdir(exist_ok=True)
        write_json(root / "channel-status.json", result)
    return result


def process(c, folder, archive):
    from .intake import next_due
    path = folder/"receipt.json"
    if not path.exists() and not path.is_symlink():
        return
    if path.resolve()!=path or not path.is_file() or path.stat().st_size>1_000_000:
        raise ValueError("官方回执异常")
    receipt = json.loads(path.read_bytes())
    if not isinstance(receipt,list) or len(receipt)>2:
        raise ValueError("官方回执条目数量异常")
    for item in receipt:
        state = item["state"]
        source = {"ACT":BSSS,"QLD":QCAA}[state] + (" · 核准原件" if archive else " · 官方采集")
        stamp = item["stamp"]
        datetime.fromisoformat(stamp)
        if c.execute("select 1 from runs where source=? and stamp=?", (source,stamp)).fetchone():
            continue
        bid = None
        try:
            records = item["records"]
            if not isinstance(records,list) or len(records)>2000:
                raise ValueError('官方记录数量异常')
            if item.get("error"):
                step = str(item.get("step", ""))[:48]
                reason = (step + " · " if step else "") + item["error"]
                status,detail = "Blocked", "本次未更新，保留原值。" + reason[:220]
            elif not records:
                status,detail = "Pending","尚无已匹配的官方资料"
            else:
                bid,count = ingest(c,state,records,folder,item.get("index"),archive)
                status,detail = "Checked",f"核验 {len(records)} 份，新增待审 {count} 条"
            if item.get("missing"):
                detail += f"；{len(item['missing'])} 份缺少校级正文或返回 404，未按零处理"
                if status=="Checked":
                    status="Pending"
        except Exception as err:
            status, detail = "Failed", str(err)[:220]
        with c:
            c.execute("insert into runs values(NULL,?,?,?,?,?,?,?)",
                      (source,state,stamp,reported_due(item,next_due(date.today())),status,detail,bid))
        print(state, status, detail, flush=True)


if __name__=="__main__":
    if sys.argv[1]=="prepare":
        with closing(connect()) as conn:
            prepare(conn,ROOT.parent/"public"/"official",date.today(),"--history" in sys.argv)
    elif sys.argv[1]=="consume":
        with closing(connect(True)) as conn:
            consume(conn)
            channel_report(conn)
