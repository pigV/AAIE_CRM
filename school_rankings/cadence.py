"""Per-source cadence for confined public collectors. No CRM imports or credentials."""
from datetime import date, timedelta
from hashlib import sha256
import json
import os
import re
import subprocess
import time
from urllib.parse import urlsplit


def active_year(today):
    return today.year - int(today.month <= 2)


def next_check(today, state, year, repeats=0, blocked=False):
    if blocked:
        return today + timedelta(days=7)
    if year < active_year(today):
        return (today.replace(day=28) + timedelta(days=4)).replace(day=1)
    if state == "WA" and year == active_year(today) and today.month in (12, 1, 2):
        return today + timedelta(days=1)
    if repeats >= 4:
        return today + timedelta(days=14)
    # Next Monday or Thursday, including a catch-up after a missed run.
    return today + timedelta(days=min((day-today.weekday()) % 7 or 7 for day in (0,3)))


def conditional(url, validators):
    """A 304 is usable only with a separately verified cached body."""
    flags = []
    for key, header in (("etag","If-None-Match"), ("last-modified","If-Modified-Since")):
        value = validators.get(key)
        if isinstance(value,str) and re.fullmatch(r"[ -~]{1,512}",value):
            flags.extend(["-H",header+": "+value])
    response = subprocess.run(["/usr/bin/curl","-q","--proto","=https","--max-time","30",
        "--max-filesize","12000000","-sS","-A","AAIE-School-Results/1.0","-D","-",*flags,url],
        capture_output=True,check=True).stdout
    while True:
        head,sep,response = response.partition(b"\r\n\r\n")
        first,_,headers = head.partition(b"\r\n")
        if not sep or not re.match(rb"HTTP/[\d.]+ \d{3}",first):
            raise ValueError("响应头无效")
        status = int(first.split()[1])
        if status >= 200 and b"connection established" not in first.lower():
            break
    if status == 304 and flags:
        return None, validators
    if status != 200:
        raise ValueError(f"HTTP {status}")
    meta = {}
    for line in headers.decode("latin1").splitlines():
        name,_,value = line.partition(":")
        if name.lower() in ("last-modified","etag"):
            meta[name.lower()] = value.strip()
    return response, meta


class Schedule:
    def __init__(self, folder, name, today, force=False):
        self.folder, self.today, self.force = folder,today,force
        self.school_pages = name == "school"
        self.name = name
        self.retry = set(json.loads(os.environ.get("RANKING_RETRY_KEYS", "[]")))
        self.path = folder / (name+"-schedule.json")
        self.data = {}
        if self.path.exists():
            if self.path.resolve()!=self.path or self.path.stat().st_size>4000000:
                raise ValueError("无效的增量检查计划")
            self.data = json.loads(self.path.read_bytes())
        self.headers = {}
        self.not_modified = set()
        self.skipped = 0

    def due(self,url,year):
        if self.retry:
            suffix = {"school": f" · {year}", "official": " · 官方采集", "matrix": ""}[self.name]
            if sha256((url+suffix).encode()).hexdigest() not in self.retry:
                self.skipped += 1
                return False
        if year>active_year(self.today) and not self.force:
            self.skipped += 1
            return False
        host = urlsplit(url).netloc
        row = self.data.get(f"{year} {url}",{})
        if (self.data.get("blocked "+host,"") > self.today.isoformat() or
                not self.retry and not self.force and row.get("due","") > self.today.isoformat()):
            self.skipped += 1
            return False
        return True

    def fetch(self,url,request=conditional):
        prior = self.data.get(url,{})
        digest = prior.get("sha256","")
        content = None
        if re.fullmatch("[a-f0-9]{64}",digest):
            path = self.folder / digest
            if path.is_file() and path.resolve()==path and path.stat().st_size<=12000000:
                raw = path.read_bytes()
                if sha256(raw).hexdigest()==digest:
                    content = raw
        body,meta = request(url,prior if content is not None else {})
        if body is None:
            if content is None:
                raise ValueError("304 无可核验证据")
            self.not_modified.add(url)
            return content
        if not body:
            raise ValueError("空响应")
        self.headers[url] = meta
        return body

    def observe(self, item, state, year, url):
        key = f"{year} {url}"
        prior = self.data.get(key,{})
        error = item.get("error","")
        blocked = "403" in error or "429" in error or "访问验证" in error or "访问规则" in error or "访问受限" in error or "规则限制" in error or "限制访问" in error
        digest = item.get("sha256")
        if digest and not error:
            if url in self.headers:
                self.data[url] = dict(self.headers[url],sha256=digest)
            if url in self.not_modified:
                item["not_modified"] = True
        signature = error or digest or ""
        repeats = prior.get("repeats",0)+1 if signature and prior.get("signature")==signature else 0
        due = next_check(self.today,state,year,repeats,blocked)
        if (self.school_pages and state in ("QLD","SA") and year == active_year(self.today)
                and self.today.month in (12,1,2) and not blocked and "429" not in error):
            due = self.today + timedelta(days=1)
        due = due.isoformat()
        if blocked:
            self.data["blocked "+urlsplit(url).netloc] = due
        self.data[key] = dict(checked=self.today.isoformat(),signature=signature,repeats=repeats,due=due)
        item["next_check"] = due

    def save(self):
        tmp = self.folder / ("schedule-"+str(time.time_ns()))
        with tmp.open("x",encoding="utf-8") as stream:
            json.dump(self.data,stream,ensure_ascii=False,sort_keys=True)
        tmp.replace(self.path)


def reported_due(item, fallback):
    value = item.get("next_check")
    try:
        return date.fromisoformat(value).isoformat() if value else fallback.isoformat()
    except (ValueError,TypeError):
        return fallback.isoformat()
