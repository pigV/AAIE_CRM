"""Read individual year columns from the Brisbane results directory offline."""
from collections import Counter
from lxml import html
import json
import re

from . import stage, validate
from .registration import registry
from .review import academic

SOURCE = "School Insights · QLD"


def metrics(card, year):
    tables = card.xpath(".//table")
    if len(tables) != 1:
        return {}
    years = [h.text_content().strip() for h in tables[0].xpath("./thead/tr/th")]
    if years.count(str(year)) != 1:
        return {}
    column = years.index(str(year))
    note = " ".join(card.xpath(".//dt[.='Note']/following-sibling::dd[1]//text()"))
    # The summary headings round some strict 'above' comparisons to 'or above'.
    strict = {'its share as "above" 80': {80}, 'its shares as "above" each mark': {80, 90},
              'gives it as "above" 99': {99}}
    above = next((v for k, v in strict.items() if k in note), set())
    ambiguous = not above and re.search(r"above|more than|over|greater|less than|typo|[<>]", note, re.I)
    result = {}
    for tr in tables[0].xpath("./tbody/tr"):
        cells = [td.text_content().strip() for td in tr.xpath("./td")]
        if len(cells) != len(years):
            raise ValueError("成绩列数与年份不符")
        label = tr.xpath("string(./th)").strip()
        value = cells[column]
        if label in ("Median ATAR", "Top ATAR") and re.fullmatch(r"\d{1,2}(?:\.\d{1,3})?", value):
            metric = "Median ATAR" if label.startswith("Median") else "Highest ATAR"
        else:
            threshold = re.fullmatch(r"(80|90|95|98|99) or above", label)
            measure = re.fullmatch(r"(\d+(?:\.\d+)?)(%| students?)", value)
            if not threshold or not measure or ambiguous:
                continue
            mark = int(threshold[1])
            op = ">" if mark in above else "≥"
            unit = "%" if measure[2] == "%" else "人"
            metric = f"ATAR {op}{mark}{unit}"
            value = measure[1]
        if metric in result:
            raise ValueError("成绩指标重复")
        result[metric] = float(value)
    return result


def candidates(c, data, year, root):
    page = html.fromstring(data.decode("utf-8-sig"))
    if "Brisbane school ATAR results" not in page.xpath("string(//title)"):
        raise ValueError("昆州成绩页标题不符")
    schools = list(c.execute("select * from directory where state='QLD'"))
    _, registered = registry(schools, root)
    counts = Counter(s["name"].casefold() for s in schools)
    ids = {s["name"].casefold(): s for s in schools if counts[s["name"].casefold()] == 1
           and registered.get(s["id"], ("",))[0] == "已核对"}
    cards = page.xpath("//li[@data-name and @data-school='figures']")
    if not cards:
        raise ValueError("昆州成绩页结构已变")
    names = Counter(card.get("data-name") for card in cards)
    for card in cards:
        name = card.get("data-name")
        if name not in ids or names[name] != 1 or card.xpath("string(.//a[@class='name'])").strip().casefold() != name:
            continue
        links = card.xpath(".//a[@data-umami-event='ATAR new source']")
        if len(links) != 1 or str(year) not in links[0].text_content():
            continue
        group = card.xpath(".//span[@class='who-line'][b[normalize-space(.)=$yr]]", yr=f"{year}:")
        if len(group) != 1:
            continue
        scope = "QCE · " + group[0].text_content().split(":", 1)[1].strip()
        yield ids[name], scope, metrics(card, year)


def import_summary(c, item, data, root):
    year = item["year"]
    rows, holds = [], []
    for school, scope, values in candidates(c, data, year, root):
        sid = school["id"]
        previous = list(c.execute("""select f.metric,f.source,f.scope,f.value from facts f
            join batches b on f.batch=b.id where f.school=? and f.year=? and f.issue=''
            and (b.status in ('Pending','Approved') or f.id in (select id from visible))""", (sid, year)))
        # Supplement a missing cohort only. Never supersede a primary source.
        if any(academic(m) and source != SOURCE for m, source, _, _ in previous):
            continue
        for metric, value in values.items():
            prior = {(s, v) for m, _, s, v in previous if m == metric}
            if prior:
                if prior != {(scope, value)}:
                    holds.append(f"{sid} {metric}")
                continue
            row = dict(state="QLD", school_id=sid, name=school["name"], year=str(year),
                       metric=metric, value=str(value), scope=scope, source=SOURCE,
                       kind="third_party_results", edition="provisional", url=item["url"],
                       evidence=item["sha256"])
            validate(row)
            rows.append(row)
    bid = None
    if rows:
        payload = json.dumps(rows, sort_keys=True, ensure_ascii=False).encode()
        bid, _ = stage(c, f"brisbane-{year}.json", payload, "school-pages")
    if holds:
        return "Blocked", "原值保留，需复核 " + ", ".join(holds), bid
    return "Checked", f"新增临时成绩 {len(rows)} 条", bid
