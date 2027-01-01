"""Network-only public collector. The sandbox exposes no ledger or CRM files."""
from datetime import date, datetime, timezone
from hashlib import sha256
from pathlib import Path
from urllib.parse import urljoin, urlsplit
from urllib.robotparser import RobotFileParser
import json
import re
import subprocess
import time

from lxml import html

QCAA = "https://www.qcaa.qld.edu.au/news-data/statistics/statistics-from-2020/year-12-certification-data"
BSSS = "https://www.bsss.act.edu.au/act_senior_secondary_system/certification-data/certification-data"
AGENT = "AAIE-School-Results/1.0"
SCHOOL = re.compile(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}")
BOOK = re.compile(r"https://www\.bsss\.act\.edu\.au/__data/assets/excel_doc/\d+/\d+/(20\d\d)_public_certification_data\.xlsx")
LIMIT = 12_000_000


def school_url(uid, year):
    if not SCHOOL.fullmatch(uid) or type(year) is not int or not 2024 <= year <= date.today().year:
        raise ValueError("学校标识或届别无效")
    return f"{QCAA}/results?id={uid}&year={year}"


def files(data):
    """A date in the file path alone is insufficient for these undated spreadsheets."""
    found = {}
    for anchor in html.fromstring(data).xpath("//a[@href]"):
        title = " ".join(anchor.text_content().split())
        url = urljoin(BSSS, anchor.get("href"))
        match = BOOK.fullmatch(url)
        if not match or not re.fullmatch(match[1] + r" Public Certification Data", title, re.I):
            continue
        year = int(match[1])
        if found.setdefault(year, url) != url:
            raise ValueError("同年官方工作簿链接不唯一")
    if not found:
        raise ValueError("官方索引未列出可验证届别的工作簿")
    return found


def write_json(path, data):
    tmp = path.with_name(f"receipt-{time.time_ns()}")
    with tmp.open("x", encoding="utf-8") as out:
        json.dump(data, out, ensure_ascii=False)
    tmp.replace(path)


def save(folder, data):
    if not data or len(data) > LIMIT:
        raise ValueError("返回内容大小异常")
    digest = sha256(data).hexdigest()
    dest = folder / digest
    if not dest.exists():
        with dest.open("xb") as fp:
            fp.write(data)
    if dest.is_symlink() or dest.stat().st_size != len(data) or sha256(dest.read_bytes()).hexdigest() != digest:
        raise ValueError("已存证据不一致")
    return digest


def collect(folder, plan, get, wait=time.sleep, schedule=None):
    receipt = []
    cohort = schedule.today.year-int(schedule.today.month<=2) if schedule else date.today().year
    for state, home in (("ACT", BSSS), ("QLD", QCAA)):
        if schedule and not schedule.due(home, cohort):
            continue
        stamp = datetime.now(timezone.utc).isoformat()
        records = []
        item = dict(state=state, stamp=stamp, records=records)
        step = "访问规则 robots.txt"
        try:
            policy = RobotFileParser()
            robots = get("https://" + urlsplit(home).hostname + "/robots.txt").decode("utf-8-sig")
            if not re.search(r"(?im)^\s*user-agent\s*:", robots) or re.search(r"<(?:html|!doctype)", robots, re.I):
                raise ValueError("未取得有效访问规则")
            policy.parse(robots.splitlines())

            def fetch(url):
                if not policy.can_fetch(AGENT, url) or policy.request_rate(AGENT):
                    raise ValueError("网站规则限制")
                wait(max(2, policy.crawl_delay(AGENT) or 0))
                body = schedule.fetch(url) if schedule else get(url)
                if b"cf-chl-" in body[:6000] or b"Just a moment..." in body[:6000]:
                    raise ValueError("访问验证页")
                if schedule and url in schedule.headers:
                    schedule.data[url] = dict(schedule.headers[url],sha256=save(folder,body))
                return body

            if state == "ACT":
                step = "BSSS 工作簿索引"
                index = fetch(home)
                item["index"] = save(folder, index)
                for year, url in files(index).items():
                    if 2024 <= year <= date.today().year:
                        if schedule and not schedule.due(url,year):
                            continue
                        step = f"BSSS {year} 工作簿"
                        data = fetch(url)
                        if not data.startswith(b"PK\x03\x04"):
                            raise ValueError("返回内容不是 XLSX")
                        records.append(dict(year=year, url=url, sha256=save(folder, data)))
                        if schedule:
                            schedule.observe(records[-1],state,year,url)
            else:
                for uid, year in plan[:48]:
                    step = f"QCAA {year} 校级页面"
                    url = school_url(uid, year)
                    try:
                        data = fetch(url)
                    except ValueError as err:
                        if str(err) != "HTTP 404":
                            raise
                        item.setdefault("missing", []).append([uid,year,"404"])
                        continue
                    if b"Senior Education Profile" not in data and b"(SEP)" not in data:
                        item.setdefault("missing", []).append([uid,year,"未返回校级正文"])
                        continue
                    records.append(dict(year=year, url=url, uid=uid, sha256=save(folder, data)))
        except (OSError, ValueError, TypeError, html.etree.ParserError, subprocess.SubprocessError) as err:
            item["step"] = step
            item["error"] = str(err)[:160]
        if schedule:
            schedule.observe(item,state,cohort,home)
        receipt.append(item)
        print(state, len(records), item.get("step", ""), item.get("error", "OK"), flush=True)
    write_json(folder / "receipt.json", receipt)
    return receipt


if __name__ == "__main__":
    from public_fetch import get
    root = Path.cwd()
    if root != Path(__file__).resolve().parents[1] / "STAGING_DATA/public/official":
        raise RuntimeError("仅允许隔离公开目录")
    plan = root / "plan.json"
    if plan.is_symlink() or plan.stat().st_size > 65536:
        raise ValueError("采集计划异常")
    from cadence import Schedule
    import sys
    schedule = Schedule(root,"official",date.today(),"--force" in sys.argv)
    collect(root, json.loads(plan.read_bytes()), get,schedule=schedule)
    schedule.save()
