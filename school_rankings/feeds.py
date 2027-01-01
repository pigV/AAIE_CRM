"""Optional licensed feeds. Host configuration is local only. No URLs from browser forms."""
import ipaddress
import json
import re
import socket
import urllib.request
from urllib.parse import urlsplit
from urllib.robotparser import RobotFileParser
from datetime import date
from . import ROOT,STATES,parse,stage,now
from .adapters import normalize


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs):
        raise ValueError("不自动跟随重定向")


def fetch(url):
    parts=urlsplit(url)
    if (parts.scheme!="https" or parts.port not in (443,None) or parts.username is not None
            or parts.fragment or parts.query or not parts.hostname or not parts.hostname.endswith((".edu.au",".gov.au",".com.au"))):
        raise ValueError("只允许已授权的澳洲 HTTPS 公开文件地址")
    addresses=socket.getaddrinfo(parts.hostname,443,type=socket.SOCK_STREAM)
    if not addresses or any(not ipaddress.ip_address(x[4][0]).is_global for x in addresses):
        raise ValueError("拒绝非公开地址")
    opener=urllib.request.build_opener(NoRedirect())
    agent="AAIE-School-Results/1.0"
    def get(location,limit):
        req=urllib.request.Request(location,headers={"User-Agent":agent})
        with opener.open(req,timeout=15) as response:
            data=response.read(limit+1)
            if response.status!=200 or len(data)>limit:
                raise ValueError("未取得完整文件")
            return data
    robots=RobotFileParser()
    robots.parse(get("https://"+parts.hostname+"/robots.txt",512000).decode("utf-8-sig").splitlines())
    if not robots.can_fetch(agent,url) or robots.crawl_delay(agent) or robots.request_rate(agent):
        raise ValueError("来源存在访问限制，转人工处理")
    return get(url,12000000)


def poll(c,due,force=False):
    config=ROOT/"authorized-feeds.json"
    if not config.is_file() or config.is_symlink():
        return
    today=date.today()
    for item in json.loads(config.read_text()):
        state=item["state"]
        if state not in STATES or not item.get("permission_reference") or not item.get("enabled"):
            continue
        if state=="VIC" and "vcaa" in item["url"].lower():
            raise ValueError("VCAA 仅接收现有采集任务输出")
        for year in ([today.year-1,today.year] if today.month<3 else [today.year]):
            url=item["url"].replace("{year}",str(year))
            label=item["name"]+" · "+str(year)
            if not force and c.execute("select 1 from runs where state=? and source=? and due>?",
                                        (state,label,today.isoformat())).fetchone():
                continue
            bid=None
            try:
                if "{year}" not in item["url"] or not re.fullmatch(r"[A-Za-z0-9_.-]+",item["filename"]):
                    raise ValueError("来源必须指定年度变量及文件名")
                from pathlib import Path
                name,data=normalize(c,state,Path(item["filename"]),fetch(url))
                records=parse(name,data)
                if any(r.get("state")!=state or r.get("year")!=str(year) for r in records):
                    raise ValueError("年份或州别不符")
                bid,_=stage(c,name,data,"feed")
                status,detail="Checked",url
            except Exception as err:
                status,detail="Failed",str(err)[:240]
            with c:
                c.execute("insert into runs values(NULL,?,?,?,?,?,?,?)",
                          (label,state,now(),due.isoformat(),status,detail,bid))

