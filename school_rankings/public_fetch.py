"""Standalone public fetcher, executed only by the confined launcher. No CRM imports."""
from datetime import datetime,timezone,date
from pathlib import Path
from urllib.robotparser import RobotFileParser
from hashlib import sha256
import subprocess,json,time,sys
if __package__:
    from .matrix import address, HOST
else:
    from matrix import address, HOST


def get(url):
    out=subprocess.run(["/usr/bin/curl","-q","--proto","=https","--max-time","30","--max-filesize","12000000",
        "-sS","-A","AAIE-School-Results/1.0","-w","\\n%{http_code} %{redirect_url}",url],check=True,capture_output=True).stdout
    body, status = out.rsplit(b"\n", 1)
    code, _, target = status.partition(b" ")
    # Permit only the Department's verified robots.txt move. Never follow data redirects.
    if (url == "https://www.det.wa.edu.au/robots.txt" and code in (b"301", b"302")
            and target == b"https://www.education.wa.edu.au/robots.txt"):
        return get(target.decode("ascii"))
    if code != b"200":
        raise ValueError("HTTP " + code.decode())
    return body


def run(years, schedule=None):
    folder=Path.cwd()
    if folder!=Path(__file__).resolve().parents[1]/"STAGING_DATA/public":
        raise RuntimeError("非隔离采集目录")
    policy=RobotFileParser()
    rules_loaded=False
    agent="AAIE-School-Results/1.0"
    receipt=[]
    for state in ("NSW","VIC"):
        for year in years:
            url=address(state,year)
            if schedule and not schedule.due(url,year):
                continue
            item=dict(state=state,year=year,url=url,stamp=datetime.now(timezone.utc).isoformat())
            try:
                if not rules_loaded:
                    rules = get(HOST+"robots.txt").decode("utf-8-sig")
                    if "<html" in rules.lower() or "user-agent:" not in rules.lower():
                        raise ValueError("未取得有效访问规则")
                    policy.parse(rules.splitlines())
                    rules_loaded=True
                if not policy.can_fetch(agent,url) or policy.request_rate(agent):
                    raise ValueError("网站访问受限")
                time.sleep(max(2,policy.crawl_delay(agent) or 0))
                data=schedule.fetch(url) if schedule else get(url)
                if b"cf-chl-" in data[:6000] or b"Just a moment..." in data[:6000]:
                    raise ValueError("访问验证页")
                digest=sha256(data).hexdigest()
                path=folder/digest
                if not path.exists():
                    with path.open("xb") as f:
                        f.write(data)
                if path.is_symlink() or sha256(path.read_bytes()).hexdigest()!=digest:
                    raise ValueError("证据校验不符")
                item["sha256"]=digest
            except (OSError,subprocess.SubprocessError,ValueError) as e:
                item["error"]=str(e)[:160]
            if schedule:
                schedule.observe(item,state,year,url)
            receipt.append(item)
            print(state,year,item.get("error","OK"),flush=True)
    dest=folder/"matrix-receipt.json"
    temp=folder/("receipt-"+str(time.time_ns()))
    with temp.open("x") as f:
        json.dump(receipt,f)
    temp.replace(dest)


if __name__=="__main__":
    today=date.today()
    from cadence import Schedule
    schedule=Schedule(Path.cwd(),"matrix",today,"--force" in sys.argv)
    run(range(2024,today.year+1),schedule)
    schedule.save()
