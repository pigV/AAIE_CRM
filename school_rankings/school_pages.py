"""Public school result pages. Plain HTTPS only, no credentials or CRM imports."""
from datetime import date, datetime, timezone
from hashlib import sha256
from pathlib import Path
from urllib.parse import urlsplit
from urllib.robotparser import RobotFileParser
import json
import re
import subprocess
import time

AGENT = "AAIE-School-Results/1.0"
# Stable directory IDs must also match state and canonical name at import.
# A URL is only a candidate. A dated page and an unambiguous value are required.
SITES = {
    "stmarks_wa": ("WA", 1051, "St Mark's Anglican Community School", "WACE",
        "https://www.stmarks.wa.edu.au/news/class-of-{year}-results"),
    "pac_adelaide": ("SA", 1017, "Prince Alfred College", "SACE",
        "https://pac.edu.au/about/student-success-stories/"),
    "sthildas_qld": ("QLD", 981, "St Hilda's School", "QCE · 全届",
        "https://www.sthildas.qld.edu.au/news/class-of-{year}-celebrates-outstanding-atar-results"),
    "carey": ("WA", -93882604988669, "Carey Baptist College", "WACE · Harrisdale",
        "https://carey.wa.edu.au/harrisdale/secondary/"),
    "genesis": ("QLD", -229546347159050, "Genesis Christian College", "QCE",
        "https://www.genesis.qld.edu.au/senior-school-yrs-11-12/atar-results-2021/"),
    "somerville_summary": ("QLD", -229791178044877, "Somerville House", "QCE",
        "https://www.somerville.qld.edu.au/learning/academic-performance/"),
    "allsaints": ("WA", 1045, "All Saints' College", "WACE · eligible students",
        "https://www.allsaints.wa.edu.au/why-asc/academic-success"),
    "johnxxiii": ("WA", -188949330719688, "John XXIII College", "WACE",
        "https://www.johnxxiii.edu.au/about/academic-performance/"),
    "sthildas": ("WA", 1060, "St Hilda's Anglican School for Girls", "WACE · 校方公告 · 高于分数线",
        "https://www.sthildas.wa.edu.au/about/our-academic-success/"),
    "stmarks": ("WA", 1051, "St Mark's Anglican Community School", "WACE",
        "https://www.stmarks.wa.edu.au/"),
    "hale": ("WA", 1058, "Hale School", "WACE · Year 12 students",
        "https://www.hale.wa.edu.au/academic-achievement/"),
    "chisholm": ("WA", -88970975113290, "Chisholm Catholic College", "WACE · 校方年度成绩",
        "https://www.chisholm.wa.edu.au/{year}-wace-results/"),
    "mindarie": ("WA", 657, "Mindarie Senior College", "WACE",
        "https://www.mindarie.wa.edu.au/{year}-year-12-student-successes/"),
    "somerset": ("QLD", 977, "Somerset College", "QCE",
        "https://www.somerset.qld.edu.au/news/celebrating-the-outstanding-achievements-of-the-class-of-{year}"),
    "kinross": ("NSW", 884, "Kinross Wolaroi School", "HSC", ""),
    "ravenswood": ("NSW", 903, "Ravenswood School for Girls", "HSC · 学校成绩汇总页", ""),
    "girton": ("VIC", 818, "Girton Grammar School", "VCE", ""),
    "radford": ("ACT", -273978496384250, "Radford College", "BSSS",
        "https://www.radford.act.edu.au/celebrating-outstanding-year-12-results/"),
    "somerville": ("QLD", -229791178044877, "Somerville House", "QCE",
        "https://www.somerville.qld.edu.au/{year}-academic-achievements/"),
    "alvernia": ("QLD", 968, "Mount Alvernia College", "QCE",
        "https://www.mta.qld.edu.au/{year}-academic-achievements/"),
    "moreton": ("QLD", 967, "Moreton Bay College", "QCE",
        "https://mbc.qld.edu.au/class-of-{year}-atar/"),
    "newman": ("WA", -149276374040464, "Newman College", "WACE",
        "https://www.newman.wa.edu.au/wace-results/"),
    "bunbury": ("WA", -53144381579668, "Bunbury Catholic College", "WACE",
        "https://www.bunburycatholic.wa.edu.au/about/academic-results/"),
    "duncraig": ("WA", -12219751017587, "Duncraig Senior High School", "WACE",
        "https://www.duncraigshs.wa.edu.au/teaching-and-learning/year-11-12/"),
    "paterson": ("QLD", 936, "A B Paterson College", "QCE",
        "https://www.abpat.qld.edu.au/news/class-of-{year}-atar-achievements"),
    "bgs": ("QLD", 945, "Brisbane Grammar School", "QCE",
        "https://www.brisbanegrammar.com/life-at-bgs/academic-results"),
    "bggs": ("QLD", -21746668997267, "Brisbane Girls Grammar School", "QCE",
        "https://www.bggs.qld.edu.au/school/academic-results"),
    "pedare": ("SA", -150293363076833, "Pedare Christian College", "SACE",
        "https://www.pedarecc.sa.edu.au/{year}-sace-results/"),
    "nuri": ("SA", -21649176515932, "Nuriootpa High School", "SACE",
        "https://www.nurihs.sa.edu.au/{year}-sace-results/"),
    "blackfriars": ("SA", 1006, "Blackfriars Priory School", "SACE",
        "https://blackfriars.sa.edu.au/{year}-sace-results-dux-proxime-accessit-announced/"),
    "pembroke": ("SA", 1014, "Pembroke School", "SACE",
        "https://www.pembroke.sa.edu.au/year-12-sace-results-{year}"),
    "patricks": ("TAS", -116053866847865, "St Patrick's College", "TCE",
        "https://www.stpatricks.tas.edu.au/newsletters/issue-1-{next_year}"),
    "darwin": ("NT", -129173342989242, "Darwin High School", "NTCET",
        "https://darwinhigh.nt.edu.au/"),
    "burgmann": ("ACT", -92725060593080, "Burgmann Anglican School", "BSSS",
        "https://www.burgmann.act.edu.au/news/class-of-{year}-results"),
    "marist": ("ACT", -215977667143846, "Marist College", "BSSS",
        "https://www.maristc.act.edu.au/learning/high-achievers"),
    "mackillop": ("ACT", -201226733154232, "St Mary MacKillop College", "BSSS",
        "https://www.mackillop.act.edu.au/index.php/news-events/college-news/item/year-12-results-{year}"),
    "christ": ("WA", 1066, "Christ Church Grammar School", "WACE",
        "https://www.ccgs.wa.edu.au/about/academic-results/"),
    "mercedes": ("WA", -29150371934715, "Mercedes College", "WACE",
        "https://www.mercedes.wa.edu.au/{year}-mercedes-college-wace-results/"),
    "smc": ("TAS", -262751140309303, "St Mary's College", "TCE",
        "https://www.smc.tas.edu.au/news/{year}-atar-results/"),
    "friends": ("TAS", 1038, "The Friends' School", "TCE",
        ""),
    "ignatius": ("SA", 1019, "Saint Ignatius' College", "SACE",
        "https://ignatius.sa.edu.au/enrolment/academic-achievements-{year}"),
    "peters": ("SA", 1026, "St Peter's College", "SACE",
        "https://www.stpeters.sa.edu.au/news/celebrating-the-class-of-{year}/"),
    "hamilton": ("SA", 347, "Hamilton Secondary College", "SACE",
        "https://www.hamcoll.sa.edu.au/latest-news/{year}-sace-results/"),
    "flinders": ("QLD", 964, "Matthew Flinders Anglican College", "QCE",
        ""),
    "clayfield": ("QLD", -58410454397095, "Clayfield College", "QCE",
        "https://www.clayfield.qld.edu.au/news/class-of-{year}-atar-results"),
    "ormiston": ("QLD", 971, "Ormiston College", "QCE",
        "https://www.ormistoncollege.com.au/news/congratulations-to-the-class-of-{year}"),
    "pulteney": ("SA", 1018, "Pulteney Grammar School", "SACE",
        "https://www.pulteney.sa.edu.au/outstanding-{year}-year-12-results/"),
    "perth": ("WA", -83758669566341, "Perth Modern School",
        "WACE · The West Australian · 高分获奖科目数",
        "https://www.perthmodern.wa.edu.au/wace-results/"),
    "rossmoyne": ("WA", -90245249005827, "Rossmoyne Senior High School", "WACE",
        "https://www.rossmoyne.wa.edu.au/about/achievements/"),
    "fahan": ("TAS", -191042398098807, "Fahan School", "TCE",
        "https://www.fahan.tas.edu.au/tce%2Batar-results"),
    "cggs": ("ACT", 1003, "Canberra Girls' Grammar School", "BSSS + IBDP",
        "https://www.cggs.act.edu.au/news/year-12-class-of-{year}-combined-results-and-achievements"),
    "rendall": ("NT", -67504236185192, "Haileybury Rendall School", "VCE · Berrimah",
        "https://www.haileyburyrendall.com.au/news/class-of-{year}-vce-results"),
    "citipointe": ("QLD", 950, "Citipointe Christian College", "QCE",
        "https://citipointe.qld.edu.au/news/atar-results-citipointe-class-of-{year}"),
}

# Verified Schools Online codes. These are not CRM primary keys.
WA_CODES = {
    "4001": (-12124498515449, "Albany Senior High School"),
    "4002": (513, "Applecross Senior High School"),
    "4003": (515, "Armadale Senior High School"),
    "4004": (521, "Balcatta Senior High School"),
    "4005": (535, "Belmont City College"),
    "4008": (-24597491390873, "Bunbury Senior High School"),
    "4009": (-273201989302671, "Busselton Senior High School"),
    "4012": (-209172441677421, "Churchlands Senior High School"),
    "4014": (-175860751963876, "Collie Senior High School"),
    "4015": (577, "Cyril Jackson Senior Campus"),
    "4017": (592, "Eastern Hills Senior High School"),
    "4018": (-183988838533270, "Esperance Senior High School"),
    "4020": (-141926116461744, "Governor Stirling Senior High School"),
    "4022": (614, "Hampton Senior High School"),
    "4023": (-134341517065880, "Harvey Senior High School"),
    "4025": (-80183332593279, "John Curtin College Of The Arts"),
    "4026": (621, "John Forrest Secondary College"),
    "4027": (624, "Kalamunda Senior High School"),
    "4028": (-142128964158323, "Katanning Senior High School"),
    "4029": (629, "Kent Street Senior High School"),
    "4032": (-260530417382744, "Manjimup Senior High School"),
    "4033": (-145898500356472, "Margaret River Senior High School"),
    "4034": (654, "Melville Senior High School"),
    "4036": (-198524095725957, "Dianella Secondary College"),
    "4038": (663, "Mount Lawley Senior High School"),
    "4039": (-214420463726280, "Narrogin Senior High School"),
    "4041": (-73809167224175, "Northam Senior High School"),
    "4042": (-83758669566341, "Perth Modern School"),
    "4043": (-221297719116883, "Pinjarra Senior High School"),
    "4048": (-90245249005827, "Rossmoyne Senior High School"),
    "4049": (570, "Como Secondary College"),
    "4050": (523, "Balga Senior High School"),
    "4051": (659, "Morley Senior High School"),
    "4053": (-127746991533027, "Hedland Senior High School"),
    "4054": (694, "Rockingham Senior High School"),
    "4055": (718, "Thornlie Senior High School"),
    "4056": (-230603576312737, "Karratha Senior High School"),
    "4057": (559, "Carine Senior High School"),
    "4058": (628, "Kelmscott Senior High School"),
    "4059": (673, "North Lake Senior Campus"),
    "4064": (-188558835944751, "Broome Senior High School"),
    "4066": (-274028789619762, "Bullsbrook College"),
    "4072": (-245468980928401, "Denmark Senior High School"),
    "4110": (603, "Girrawheen Senior High School"),
    "4112": (631, "Kiara College"),
    "4113": (644, "Lynwood Senior High School"),
    "4114": (-72461198485791, "Newman Senior High School"),
    "4116": (-114437110715469, "Darling Range Sports College"),
    "4118": (-25937983931495, "Swan View Senior High School"),
    "4121": (709, "Southern River College"),
    "4122": (610, "Greenwood College"),
    "4123": (-209314229396695, "East Kimberley College"),
    "4125": (724, "Wanneroo Secondary College"),
    "4126": (-69107485611804, "Willetton Senior High School"),
    "4128": (699, "Safety Bay Senior High School"),
    "4129": (-12219751017587, "Duncraig Senior High School"),
    "4132": (-140269531020401, "Cecil Andrews College"),
    "4133": (-193652844957380, "Lesmurdie Senior High School"),
    "4134": (725, "Warwick Senior High School"),
    "4137": (-232362956941880, "North Albany Senior High School"),
    "4140": (-176252191583001, "Ocean Reef Senior High School"),
    "4141": (-112575415754871, "School Of Isolated And Distance Education"),
    "4143": (641, "Leeming Senior High School"),
    "4144": (740, "Woodvale Secondary College"),
    "4146": (-273851209561675, "Australind Senior High School"),
    "4148": (572, "Coodanup College"),
    "4150": (637, "Lakeland Senior High School"),
    "4153": (-158227054455304, "Belridge Secondary College"),
    "4163": (-191692398948376, "Geraldton Senior High School"),
    "4165": (701, "Sevenoaks Senior College"),
    "4166": (-232277446092054, "Halls Head College"),
    "4168": (-68201759011292, "Shenton College"),
    "4171": (657, "Mindarie Senior College"),
    "4172": (632, "Kinross College"),
    "4174": (554, "Canning Vale College"),
    "4176": (-29928554623593, "Comet Bay College"),
    "4177": (-55884161893368, "Ellenbrook Secondary College"),
    "4178": (-156536929449536, "Cape Naturaliste College"),
    "4181": (517, "Ashdale Secondary College"),
    "4182": (-264752016441355, "Eastern Goldfields College"),
    "4183": (-160134204837851, "Dalyellup College"),
    "4184": (519, "Atwell College"),
    "4190": (522, "Baldivis Secondary College"),
    "4191": (-6260325619270, "Butler College"),
    "4192": (-264633589830618, "Joseph Banks Secondary College"),
    "4193": (550, "Byford Secondary College"),
    "4196": (-113959685993019, "John Tonkin College"),
    "4198": (-65247174173433, "Harrisdale Senior High School"),
    "4199": (-226487109283111, "Coastal Lakes College"),
    "4200": (-243776438144892, "Western Australian College Of Agriculture - Narrogin"),
    "4201": (-182084224494211, "Western Australian College Of Agriculture - Cunderdin"),
    "4202": (-207574199849541, "Western Australian College Of Agriculture - Denmark"),
    "4204": (-223872097521738, "Western Australian College Of Agriculture - Harvey"),
    "4206": (599, "Fremantle College"),
    "4207": (-20809071621812, "Yanchep Secondary College"),
    "4208": (-231067424220882, "Ridge View Secondary College"),
    "4209": (-207858455643485, "Aveley Secondary College"),
    "4210": (-207105164589139, "Hammond Park Secondary College"),
    "4211": (-89255059555850, "Alkimos College"),
    "4213": (-141578974346440, "Bob Hawke College"),
    "4996": (-228595577869797, "Champion Bay Senior High School"),
}
for code, (sid, name) in WA_CODES.items():
    SITES["wa" + code] = (
        "WA", sid, name, "WACE · eligible students",
        "https://www.det.wa.edu.au/schoolsonline/senior_sec.do?pageID=SM15&schoolID=" + code,
    )

SITES.update({
    "perth_college": ("WA", 1052, "Perth College", "WACE · ATAR eligible",
        "https://perthcollege.wa.edu.au/celebrating-excellence-class-of-{year}/"),
    "stuartholme": ("QLD", 988, "Stuartholme School", "QCE · ATAR eligible",
        "https://stuartholme.com/celebrating-the-academic-achievements-of-stuartholmes-class-of-{year}/"),
    "prescott_south": ("SA", 1016, "Prescott College Southern", "SACE · Year 12",
        "https://prescottsouthern.sa.edu.au/"),
    "brisbane_results": ("QLD", None, "", "", "https://schoolinsights.com.au/brisbane/atar-results"),
})

FIXED = {
    "kinross": {2026: "https://www.kws.nsw.edu.au/blog/2026-hsc-achievements"},
    "ravenswood": {2026: "https://www.ravenswood.nsw.edu.au/senior-school/2026-academic-results/"},
    "girton": {2026: "https://www.girton.vic.edu.au/girton-class-of-2026-rises-together/"},
    "citipointe": {2024: "https://citipointe.qld.edu.au/news/atar-results-class-of-2024"},
    "smc": {2025: "https://www.smc.tas.edu.au/news/congratulations-to-the-class-of-2015-tasc-results/"},
    "friends": {2024: "https://www.friends.tas.edu.au/2024/12/19/2024-academic-results/", 2025: "https://www.friends.tas.edu.au/2025/12/18/2025-academic-results/"},
    "peters": {2024: "https://www.stpeters.sa.edu.au/news/celebrating_the_class_of_2024/"},
    "flinders": {2025: "https://www.mfac.edu.au/flinders-class-of-2025-achieve-atar-92-28/",
                 2026: "https://www.mfac.edu.au/flinders-class-of-2026-achieve-90-85-median-atar-and-top-99-95/"},
    "clayfield": {2024: "https://www.clayfield.qld.edu.au/news/2024-atar-results-2-2"},
    "pulteney": {
        2024: "https://www.pulteney.sa.edu.au/celebrating-the-outstanding-success-of-the-class-of-2024/",
        2026: "https://www.pulteney.sa.edu.au/celebrating-the-outstanding-results-for-the-class-of-2026/",
    },
    "fahan": {
        2025: "https://www.fahan.tas.edu.au/articles/2025-12-17-outstanding-2025-tce-results",
        2026: "https://www.fahan.tas.edu.au/articles/2026-12-16-2026-fahan-school-tce-results",
    }
}


def targets(today, history=False):
    # Revisit the previous cohort throughout the year for delayed school reports.
    for key, site in SITES.items():
        for year in range(max(2024, today.year - 1) if not history else 2024, today.year + 1):
            if key in ("perth_college", "stuartholme", "brisbane_results", "prescott_south",
                        "stmarks_wa", "pac_adelaide", "sthildas_qld") and year < 2026:
                continue
            if key == "fahan" and year == 2024:
                continue  # preliminary 27/28 sample already tracked separately
            url = FIXED.get(key, {}).get(year, site[4].format(year=year, next_year=year+1))
            if url:
                yield key, year, url



def prioritize(folder, today, plan):
    # A hint can reorder the allowlist only. It cannot insert a URL or override backoff.
    path = folder/"school-priority.json"
    if not path.is_file() or path.resolve()!=path or path.stat().st_size>64000:
        return plan
    try:
        hint = json.loads(path.read_bytes())
    except (ValueError,OSError):
        return plan
    year = today.year - int(today.month <= 2)
    if not isinstance(hint,dict) or hint.get("year")!=year or not isinstance(hint.get("keys"),dict):
        return plan
    scores = {k:v for k,v in hint["keys"].items() if k in SITES and type(v) is int and v in (0,1)}
    return sorted(plan,key=lambda item: scores.get(item[0],2) if item[1]==year else 2)


def collect(folder, get, history=False, schedule=None):
    policies, pages, receipt = {}, {}, []
    denied = {}
    plan = targets(schedule.today if schedule else date.today(), history or schedule is not None)
    if schedule:
        plan = prioritize(folder,schedule.today,plan)
    for key, year, url in plan:
        if schedule and not schedule.due(url,year):
            continue
        item = dict(site=key, year=year, url=url, stamp=datetime.now(timezone.utc).isoformat())
        host = urlsplit(url).netloc
        step = "访问规则 robots.txt"
        try:
            if host in denied:
                step = denied[host]
                raise ValueError("HTTP 403（同站已停止）")
            if host not in policies:
                policies[host] = None
                policy = RobotFileParser()
                rules = get("https://" + host + "/robots.txt").decode("utf-8-sig")
                if re.search(r"<(?:html|!doctype)|cf-chl-", rules, re.I):
                    raise ValueError("未取得有效访问规则")
                policy.parse(rules.splitlines())
                policies[host] = policy
            policy = policies[host]
            if not policy or not policy.can_fetch(AGENT, url) or policy.request_rate(AGENT):
                raise ValueError("站点策略未确认或限制访问")
            step = "校方成绩页"
            if url not in pages:
                time.sleep(max(2, policy.crawl_delay(AGENT) or 0))
                data = schedule.fetch(url) if schedule else get(url)
                if b"cf-chl-" in data[:6000] or b"Just a moment..." in data[:6000]:
                    raise ValueError("访问验证页")
                digest = sha256(data).hexdigest()
                path = folder / digest
                if not path.exists():
                    with path.open("xb") as f:
                        f.write(data)
                if path.is_symlink() or sha256(path.read_bytes()).hexdigest() != digest:
                    raise ValueError("校方证据文件校验失败")
                pages[url] = digest
            item["sha256"] = pages[url]
        except (ValueError, OSError, subprocess.SubprocessError) as err:
            if str(err) == "HTTP 403":
                denied[host] = step
            item["step"] = step
            item["error"] = str(err)[:160]
        if schedule:
            schedule.observe(item,SITES[key][0],year,url)
        receipt.append(item)
        print(SITES[key][0], key, year, item.get("error", "OK"), flush=True)
    tmp = folder / ("school-receipt-" + str(time.time_ns()))
    with tmp.open("x") as f:
        json.dump(receipt, f)
    tmp.replace(folder / "school-receipt.json")


if __name__ == "__main__":
    import sys
    from public_fetch import get
    folder = Path.cwd()
    if folder != Path(__file__).resolve().parents[1] / "STAGING_DATA/public":
        raise RuntimeError("非隔离采集目录")
    from cadence import Schedule
    schedule = Schedule(folder,"school",date.today(),"--force" in sys.argv)
    collect(folder, get, "--history" in sys.argv, schedule)
    schedule.save()
