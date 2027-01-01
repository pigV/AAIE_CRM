"""Parse confined snapshots and stage only unambiguous new school facts."""
from datetime import date, datetime
from hashlib import sha256
import json
import re

from lxml import html, etree

from .cadence import reported_due
from . import ROOT, stage, validate
from .school_pages import SITES, targets

NUMBER = r"(?<![\d.])(\d{1,2}(?:\.\d{1,2})?)(?!\d|\.\d|\s*%)"



def dated_metrics(key, year, title, text):
    """Bind each value to the cohort, including pages reused between years."""
    median = "Median ATAR"
    top = "Highest ATAR"
    if key in ("newman", "paterson", "blackfriars", "pedare", "nuri", "pembroke", "somerville", "moreton"):
        if set(re.findall(r"\b20\d\d\b", title)) != {str(year)}:
            if key == "newman":
                return {}
            raise ValueError("标题年份不符")
    if key == "bggs":
        header = "Median 80 and above 90 and above 95 and above 99 and above "
        if text.count(header) != 1:
            raise ValueError("历史表表头不唯一")
        table = text.split(header)[1].split("BGGS students")[0]
        rows = re.findall(rf"\b{year} " + NUMBER + r" ((?:\d+(?:\.\d+)?% ){3}\d+(?:\.\d+)?%)", table)
        if not rows:
            return {}
        if len(rows) != 1:
            raise ValueError("成绩年度不唯一")
        score, rates = rows[0]
        values = [float(v.strip("%")) for v in rates.split()]
        if sorted(values, reverse=True) != values:
            raise ValueError("高分比例不一致")
        return {median: float(score), **{f"ATAR ≥{k}%": v for k,v in zip((80,90,95,99), values)}}
    patterns = {
        "newman": (median, r"the school achieved a median ATAR of " + NUMBER),
        "duncraig": (median, r"ATAR students achieved a median ATAR of " + NUMBER + rf" \({year} result\)"),
        "bunbury": (median, rf"{year} College Dux\. " + NUMBER + r" Median ATAR Across"),
        "bgs": (median, rf"Class of {year} achieved a median ATAR of " + NUMBER),
        "paterson": (median, r"a median ATAR of " + NUMBER),
        "pedare": (top, rf"{year} College Dux, [^.;]{{1,70}}, who achieved an ATAR of " + NUMBER),
        "nuri": (top, rf"Class of {year} dux, [^.;]{{1,70}}, who has achieved an ATAR of " + NUMBER),
        "pembroke": (top, r"each achieved a perfect ATAR of " + NUMBER),
        "patricks": (top, rf"The College Dux in {year} was [^.;]{{1,70}} with a TE Score of [\d.]+ and an ATAR of " + NUMBER),
        "radford": (median, rf"Class of {year} following the release of the ACT Board of Senior Secondary Studies \(BSSS\) results\.(?:(?!20\d\d|ATAR).){{0,250}}? With a median ATAR of " + NUMBER),
        "alvernia": (median, rf"Class of {year} for achieving an ATAR median of " + NUMBER),
        "somerville": (median, rf"{year} Year 12 cohort achieved a median ATAR of:? " + NUMBER),

    }
    if key == "moreton":
        # Only the maximum possible ATAR establishes the school high from a partial list.
        if re.search(rf"\b{year} Scholars ATAR Results [^\d]{{1,60}}99\.95\b", text):
            return {top: 99.95}
        return {}
    if key == "blackfriars":
        if "following adjustments" in text.casefold():
            return {}
        if "Median ATAR" in text:
            patterns[key] = (median, r"Median ATAR " + NUMBER)
        else:
            patterns[key] = (top, rf"{year} Dux [^.;]{{1,80}}perfect ATAR of " + NUMBER)
    if key not in patterns:
        return None
    metric, pattern = patterns[key]
    found = set(map(float, re.findall(pattern, text, re.I)))
    if not found and key in ("duncraig","bunbury","bgs","patricks","radford","alvernia"):
        return {}
    if len(found) != 1:
        raise ValueError("未找到唯一年度成绩")
    result = {metric: found.pop()}
    if key == "radford":
        for cutoff in (90, 95):
            rates = re.findall(rf"(?<![\d.])(\d+(?:\.\d+)?)% achieved an ATAR of {cutoff} or above\b", text)
            if len(rates) == 1 and set(re.findall(r"Class of (20\d\d)", text)) == {str(year)}:
                result[f"ATAR ≥{cutoff}%"] = float(rates[0])
    if key == "patricks":
        count = re.findall(rf"From the {year} College graduates (\d+) students received an ATAR score of 90 or more", text)
        if len(count) == 1:
            result["ATAR ≥90人"] = int(count[0])
    return result

def western_metrics(key, year, title, text):
    """Bind each group of figures to a single explicit cohort on school-owned pages."""
    pct = r"(\d{1,3}(?:\.\d{1,2})?)%"
    if key == "allsaints":
        anchor = rf"\bOur {year} Results\b"
        pattern = (anchor + " " + pct + " of our eligible cohort achieved an ATAR of 99 or above "
                   + pct + " of our eligible cohort achieved an ATAR of 98 or above "
                   + pct + " achieved an ATAR of 95 or above "
                   + pct + r" of eligible ASC students achieved an ATAR of 90 or above\b(?!\.\d)")
        metrics = ("ATAR ≥99%", "ATAR ≥98%", "ATAR ≥95%", "ATAR ≥90%")
    elif key == "sthildas":
        anchor = rf"\bIn {year}, St Hilda['’]s students achieved outstanding academic results,"
        pattern = (anchor + " including " + pct + " with an ATAR above 98, " + pct
                   + " above 95 and " + pct + " above 90 and " + pct + r" above 80\b(?!\.\d)")
        metrics = ("ATAR >98%", "ATAR >95%", "ATAR >90%", "ATAR >80%")
    elif key == "johnxxiii":
        anchor = rf"\bThe Class of {year} demonstrated exceptional capability,"
        pattern = (anchor + r" with (\d+) students achieving an ATAR of 90 or above \(top 10% statewide\), "
                   r"(\d+) achieving 95 or above \(top 5%\), (\d+) achieving 98 or above \(top 2%\), "
                   r"and (\d+|three) reaching 99 or above \(top 1%\)")
        metrics = ("ATAR ≥90人", "ATAR ≥95人", "ATAR ≥98人", "ATAR ≥99人")
    elif key == "stmarks":
        anchor = rf"\bClass of {year}: Median ATAR\b"
        pattern = anchor + " " + NUMBER + "; Top score of " + NUMBER
        metrics = ("Median ATAR", "Highest ATAR")
    elif key == "hale":
        anchor = rf"\bIn {year}, (?=\d+(?:\.\d+)?% of Hale students)"
        pattern = anchor + pct + r" of Hale students achieved the Western Australian Certificate of Education \(WACE\)"
        metrics = ("WACE completion",)
    elif key in ("chisholm", "mindarie"):
        heading = "wace results" if key == "chisholm" else "year 12 student successes"
        if not title.startswith(f"{year} {heading} "):
            return {}
        if set(re.findall(r"\b(20\d\d) " + heading, text, re.I)) != {str(year)}:
            raise ValueError("西澳成绩页届别不唯一")
        if key == "chisholm":
            anchor = r"\bWACE achievement of "
            pattern = (anchor + pct + r", placing Chisholm in the top 10 CEWA schools for WACE achievement "
                       + pct + r" of ATAR students achieved an ATAR of 90 or above\b(?!\.\d)")
            metrics = ("WACE completion", "ATAR ≥90%")
        else:
            counts = re.findall(r"(?<![.\d-])\b(\d+|eight) students who achieved an ATAR (ranking of over 90|of 90 or above)\b(?!\.\d)", text)
            if len(counts) != 1:
                raise ValueError("Mindarie 分数段不唯一")
            count, threshold = counts[0]
            return {"ATAR >90人" if threshold.startswith("ranking") else "ATAR ≥90人":
                    8 if count == "eight" else int(count)}
    else:
        return None
    anchors = re.findall(anchor, text)
    if not anchors:
        return {}
    matches = list(re.finditer(pattern, text))
    if len(anchors) != 1 or len(matches) != 1:
        raise ValueError("校方年度成绩区块不唯一或格式变化")
    values = [3 if v == "three" else float(v) for v in matches[0].groups()]
    if key in ("allsaints", "sthildas", "johnxxiii", "stmarks"):
        if values != sorted(values, reverse=key == "johnxxiii"):
            raise ValueError("分数段或最高分与其他指标不一致")
    if any(m.endswith("%") and v > 100 for m, v in zip(metrics, values)):
        raise ValueError("分数段比例超出范围")
    return dict(zip(metrics, values))


def wa_completion(root, title, text, school, code, year):
    """Use the WACE denominator, never total enrolments or scaled-score percentages."""
    if (" ".join(title.split()) != "senior secondary " + school.casefold()
            or f"{school} ({code})".casefold() not in text.casefold()):
        raise ValueError("西澳教育厅学校名称或代码不符")
    tables = []
    for table in root.xpath("//table[not(.//table)]"):
        rows = [[" ".join(cell.text_content().split()) for cell in tr.xpath("./th|./td")]
                for tr in table.xpath(".//tr")]
        if rows:
            tables.append(rows)
    def row_for(header, exact):
        matches = [t for t in tables if (t[0] == header if exact else t[0][:len(header)] == header)]
        if len(matches) != 1:
            raise ValueError("西澳教育厅表头不唯一或已变化")
        rows = [r for r in matches[0][1:] if r and r[0] == str(year)]
        if len(rows) > 1:
            raise ValueError("西澳教育厅重复年度")
        return rows[0] if rows else None

    rate = row_for(["", "Eligible Year 12 Students", "Percentage achieving WACE"], True)
    if not rate:
        return {}
    cohort = row_for(["", "Y12 Students", "ATAR Only"], False)
    if (not cohort or len(cohort) < 2 or not cohort[1].isdigit() or len(rate) != 3
            or not rate[1].isdigit() or not 20 <= int(rate[1]) <= int(cohort[1])
            or not re.fullmatch(r"\d{1,3}(?:\.\d+)?%", rate[2]) or float(rate[2][:-1]) > 100):
        raise ValueError("西澳 WACE 比例或分母与年级人数不符")
    return {"WACE completion": float(rate[2][:-1])}


def strict_rates(nodes, phrase):
    """Only complete, exact percentage bullets, excluding lower bounds."""
    result = {}
    for node in nodes:
        line = " ".join(" ".join(node.itertext()).split())
        match = re.fullmatch(r"(\d{1,3}(?:\.\d+)?)\s*% " + phrase + r" (95|90)\.?", line)
        if not match:
            continue
        metric = f"ATAR >{match[2]}%"
        if metric in result or float(match[1]) > 100:
            raise ValueError("校方分段重复或超出范围")
        result[metric] = float(match[1])
    if result.get("ATAR >95%", 0) > result.get("ATAR >90%", 100):
        raise ValueError("校方分段比例矛盾")
    return result


def annual_page(key, year, root, text):
    if key == "genesis":
        headings = [h for h in root.xpath("//h4")
                    if " ".join(h.text_content().split()) == f"Congratulations to the Class of {year}!"]
        if not headings:
            return {}
        if len(headings) != 1:
            raise ValueError("重复的毕业年度")
        section = headings[0].getparent()
        if set(re.findall(r"\b20\d{2}\b", " ".join(section.itertext()))) != {str(year)}:
            raise ValueError("校方区块包含多个年度")
        return strict_rates(section.xpath(".//li"), "of students achieved an ATAR above")
    if key == "carey":
        # The school prints percentage signs on its median and Dux. Do not convert these.
        headings = re.findall(r"\bWACE Results (20\d{2})\b", text)
        if str(year) not in headings:
            return {}
        if headings != [str(year)] or "Harrisdale" not in text:
            raise ValueError("校区或届别不唯一")
        block = text.split(f"WACE Results {year}", 1)[1].split("Course Information Handbook", 1)[0]
        if len(block) > 350 or re.search(r"\b20\d{2}\b", block):
            raise ValueError("西澳年度区块变化")
        values = {}
        for label, metric in (("ATAR students above 90", "ATAR >90%"),
                              ("Achieved WACE graduation", "WACE completion")):
            hits = re.findall(label + r" (\d{1,3}(?:\.\d+)?)%", block)
            if len(hits) > 1 or hits and float(hits[0]) > 100:
                raise ValueError("校方比例不唯一或超出范围")
            if hits:
                values[metric] = float(hits[0])
        return values
    if key == "somerville_summary":
        scores = re.findall(rf"\bThe {year} Year 12 cohort achieved a median ATAR of " + NUMBER, text)
        if len(scores) > 1:
            raise ValueError("校方中位数不唯一")
        return {"Median ATAR": float(scores[0])} if scores else {}


def cohort_metrics(key, year, title, text):
    # Treat a changed denominator or duplicate statement as a manual review.
    def rate(pattern):
        hits = re.findall(pattern, text)
        if len(hits) != 1:
            raise ValueError("年度成绩或统计范围需复核")
        return float(hits[0])

    percent = r"(?<![\d.])(\d{1,3}(?:\.\d+)?)%"
    if key == "perth_college":
        if title.strip() != f"celebrating excellence: class of {year}" or f"Perth College is proud to celebrate the outstanding achievements of our Class of {year}" not in text:
            return {}
        section = text.split(f"The {year} cohort performed very well:")
        if len(section) != 2:
            return {}
        high = section[0].split("Four students achieved exceptional ATARs placing them in the top 1% of the State")
        text = section[1][:420]
        result = {"ATAR ≥80%": rate(percent + r" of eligible students achieving an ATAR of 80\+")}
        if len(high) == 2 and len(re.findall(r"\b99\.\d{2}\b", high[1])) == 4:
            result["ATAR ≥99人"] = 4
        return result
    if key == "stuartholme":
        if title.strip() != f"celebrating the academic achievements of stuartholmes class of {year} - stuartholme school":
            return {}
        return {
            "QCE completion": rate(rf"In {year}, " + percent + r" of Stuartholme students were awarded a Queensland Certificate of Education"),
            "ATAR ≥99%": rate(r"\(QCE\), with " + percent + r" achieving an ATAR of 99 or above"),
            "ATAR ≥95%": rate(percent + r" of ATAR-eligible students achieved an ATAR of 95 or above"),
            "ATAR ≥90%": rate(r"95 or above, while " + percent + r" achieved an ATAR of 90 or above"),
        }
    if "prescott college southern" not in title:
        return {}
    hits = re.findall(rf"congratulations to the class of {year}![^!%]{{0,55}}?share that " + percent +
                      r" of our Year 12 students successfully completed their SACE", text)
    return {"SACE completion": float(hits[0])} if len(hits) == 1 else {}


def extract(key, year, data):
    state, sid, school, scope, _ = SITES[key]
    root = html.fromstring(data.decode("utf-8-sig", "replace"))
    for node in root.xpath("//script|//style|//noscript"):
        node.drop_tree()
    title = root.xpath("string(//title)").casefold().replace("’", "").replace("'", "")
    text = " ".join(" ".join(root.itertext()).split())
    from .cohorts import extract_release
    release = extract_release(key,year,title,text)
    if release is not None:
        return release
    if key in ("perth_college", "stuartholme", "prescott_south"):
        return cohort_metrics(key, year, title, text)
    if re.fullmatch(r"wa\d{4}", key):
        return wa_completion(root, title, text, school, key[2:], year)
    identity = school.casefold().replace("'", "")
    if key == "paterson":
        title = title.replace("a.b. paterson", "a b paterson")
    if identity not in title and not (
        key == "genesis" and title == "year 12 atar results" and school in text
        or key == "pedare" and title == f"{year} sace results - pedare"
        or key == "blackfriars" and school in text and title.startswith(f"{year} sace results")
        or key in ("burgmann", "flinders") and school in text
        and title.startswith(f"{'flinders ' if key == 'flinders' else ''}class of {year} ")
    ):
        raise ValueError("页面学校名称不符")
    if key in ("genesis", "carey", "somerville_summary"):
        return annual_page(key, year, root, text)
    western = western_metrics(key, year, title, text)
    if western is not None:
        return western
    dated = dated_metrics(key, year, title, text)
    if dated is not None:
        return dated
    if key == "darwin":
        matches = re.findall(rf"\b(\d+) of our students successfully completed their NTCET in {year}\b", text)
        if not matches:
            return {}
        if len(matches) != 1:
            raise ValueError("证书人数不唯一")
        result = {"NTCET awards": int(matches[0])}
        bands = re.findall(rf"completed their NTCET in {year}\. (\d+) Students achieved an Australian Tertiary Admissions Rank \(ATAR\) of 90 or more\.", text)
        if len(bands) == 1:
            result["ATAR ≥90人"] = int(bands[0])
        return result
    if key == "christ":
        matches = re.findall(rf"\bThe {year} cohort [^.;]{{1,110}}achieving a median ATAR of " + NUMBER, text, re.I)
        if not matches:
            return {}
        if len(matches) != 1:
            raise ValueError("西澳校方中位数不唯一")
        results = {"Median ATAR": float(matches[0])}
        section = re.split(rf"\bThe {year} cohort\b", text, maxsplit=1, flags=re.I)[1]
        section = re.split(r"\b20\d\d\b", section)[0][:600]
        highest = re.findall(r"The highest ATAR achieved was " + NUMBER, section)
        if len(highest) > 1 or highest and float(highest[0]) < results["Median ATAR"]:
            raise ValueError("西澳最高分冲突")
        if highest:
            results["Highest ATAR"] = float(highest[0])
        return results
    if key == "peters":
        raise ValueError("恢复访问后须先核对校方统计范围")
    if key == "marist" and str(year) not in title:
        return {}
    metric = "Median ATAR"
    if key == "perth":
        tables = root.xpath("//tr[normalize-space(*[1])='YEAR' and normalize-space(*[2])='ACADEMIC LEAGUE RANKING']/ancestor::table[1]")
        if len(tables) != 1 or "The West Australian" not in text:
            raise ValueError("榜单表头或来源变化")
        lines = tables[0].xpath(".//tr[normalize-space(*[1])=$y]", y=str(year))
        if not lines:
            return {}
        rank = lines[0][1].text_content().strip() if len(lines[0]) > 1 else ""
        match = re.fullmatch(r"([1-9]\d*)(?:st|nd|rd|th)\+?", rank)
        if len(lines) != 1 or not match:
            raise ValueError("校方未提供唯一明确名次")
        if year not in (2024, 2025):
            raise ValueError("新年度榜单须确认统计口径")
        return {"rank": int(match[1])}
    if key == "rossmoyne":
        headings = [h for h in root.xpath("//h5") if h.text_content().strip() == str(year)]
        if not headings:
            return {}
        if len(headings) != 1 or headings[0].getnext() is None or headings[0].getnext().tag != "p":
            raise ValueError("年度区块变化")
        text = " ".join(headings[0].getnext().text_content().split())
        pattern = (r"school median ATAR of " + NUMBER if year != 2024
                   else NUMBER + r" school median ATAR")
    elif key == "rendall":
        if str(year) not in title and not re.search(rf"NEWS \d+ Dec {year}\b", text):
            raise ValueError("毕业年度不符")
        metric = "Highest ATAR"
        pattern = NUMBER + r" Dux ATAR was achieved"
    else:
        if str(year) not in title or len(set(re.findall(r"\b20\d\d\b", title))) != 1:
            raise ValueError("毕业年度不符")
        if key == "burgmann":
            counts = re.findall(r"\b(three|\d+) students who attained an ATAR above 99\b(?!\.\d)", text)
            if len(counts) != 1:
                raise ValueError("高分人数不唯一")
            return {"ATAR >99人": 3 if counts[0] == "three" else int(counts[0])}
        if key in ("hamilton", "smc"):
            metric = "Highest ATAR"
        pattern = {
            "somerset": rf"median ATAR for the {year} Year 12 cohort is ",
            "kinross": r"with an excellent median ATAR of ",
            "girton": r"a median ATAR of ",
            "ravenswood": r"",
            "smc": rf"(?:Dux of the College, for achieving an outstanding|{year} College Dux, [^.;]{{1,64}}, who achieved an exceptional) ATAR of ",
            "friends": r"median TCE ATAR for all students studying the TCE was ",
            "mackillop": r"Median ATAR this year was ",
            "marist": r"Our median ATAR was ",
            "mercedes": r"resulting in a median ATAR of ",
            "hamilton": r"highest ATAR score of ",
            "ignatius": r"The median ATAR was ",
            "flinders": r"median (?:Australian Tertiary Admission Rank \(ATAR\)|ATAR) of ",
            "clayfield": r"Median ATAR of ",
            "ormiston": rf"median ATAR for the Class of {year} stands at ",
            "cggs": rf"median ATAR for the Class of {year} at CGGS is ",
            "fahan": r"median ATAR (?:was an outstanding |of )",
            "pulteney": r"median ATAR (?:of |was |is )",
            "citipointe": r"Median ATAR of ",
        }[key] + NUMBER
    if key == "ravenswood":
        pattern += r" HSC Median ATAR\b"
    values = set(map(float, re.findall(pattern, text, re.I)))
    if len(values) != 1:
        raise ValueError("未找到唯一校级 ATAR")
    result = {metric: values.pop()}
    if key == "marist" and title.startswith(f"high achievers from {year} | marist college canberra"):
        for group in root.xpath("//ul[li]"):
            bullets = group.xpath("./li")
            rates = strict_rates(bullets, "of tertiary students achieved an ATAR over")
            if rates:
                years = set(re.findall(r"\b20\d{2}\b", " ".join(group.itertext())))
                if years - {str(year)} or rates.keys() & result.keys():
                    raise ValueError("校方分段跨届或重复")
                result.update(rates)
    if key == "rendall":
        for name, pattern in (
            ("Median ATAR", r"record median ATAR of " + NUMBER),
            ("ATAR ≥90%", r"(?<![\d.])(\d+(?:\.\d+)?)% of students attained an ATAR of 90 or above"),
        ):
            extra = set(map(float, re.findall(pattern, text)))
            if len(extra) == 1:
                result[name] = extra.pop()
    if key == "clayfield":
        top = set(re.findall(r"Highest ATAR of " + NUMBER, text))
        if len(top) == 1:
            result["Highest ATAR"] = float(top.pop())
        for cutoff in (80, 90, 95):
            rates = set(re.findall(rf"(?<![\d.])(\d+(?:\.\d+)?)% of ATAR candidates obtained an ATAR greater than or equal to {cutoff}\b(?!\.\d)", text))
            if len(rates) == 1:
                result[f"ATAR ≥{cutoff}%"] = float(rates.pop())
    if key == "citipointe":
        top = set(re.findall(r"Our top student [^.;]{1,75}?received " + NUMBER, text))
        if len(top) == 1:
            result["Highest ATAR"] = float(top.pop())
        counts = set(re.findall(r"(\d+) Students received a ATAR 99\.00 and above", text))
        if len(counts) == 1:
            result["ATAR ≥99人"] = int(counts.pop())
        for cutoff in (80, 90, 95):
            rates = set(re.findall(rf"ATAR {cutoff} and above: (\d+(?:\.\d+)?)%", text))
            if len(rates) == 1:
                result[f"ATAR ≥{cutoff}%"] = float(rates.pop())
    return result


def import_page(c, item, folder, root=None):
    key, year = item["site"], item["year"]
    state, sid, school, scope, _ = SITES[key]
    if item.get("error"):
        if not isinstance(item["error"], str):
            raise ValueError("校方状态无效")
        if item["error"].startswith("HTTP 403") or item["error"] == "访问验证页":
            return "Blocked", f"{item.get('step', '校方采集')} · {item['error']}，保留原值", None
        if item["error"] == "HTTP 404" and item.get("step") != "访问规则 robots.txt":
            return "Pending", "页面尚不可用 HTTP 404", None
        raise ValueError(item["error"])
    digest = item["sha256"]
    if not re.fullmatch("[a-f0-9]{64}", digest):
        raise ValueError("证据摘要无效")
    path = folder / digest
    if path.resolve() != path or not path.is_file() or path.stat().st_size > 12000000:
        raise ValueError("无有效证据文件")
    data = path.read_bytes()
    if sha256(data).hexdigest() != digest:
        raise ValueError("证据校验不符")
    if key == "brisbane_results":
        from .brisbane import import_summary
        return import_summary(c, item, data, ROOT if root is None else root)
    if not c.execute("select 1 from directory where id=? and name=? and state=?",
                     (sid, school, state)).fetchone():
        raise ValueError("目录身份不符")
    values = extract(key, year, data)
    if not values:
        return "Pending", "尚无对应年度区块", None
    rows = []
    for metric, value in values.items():
        scope = SITES[key][3]
        row = dict(state=state, school_id=sid, name=school, year=str(year), scope=scope,
                   metric=metric, value=str(value), source="School · "+str(sid),
                   kind="school", url=item["url"], evidence=digest)
        if key == "pac_adelaide" and metric != "Highest ATAR":
            scope = row["scope"] = f"{year} · 全校综合（SACE 与 IB）"
        if key == "stuartholme" and metric in ("QCE completion", "ATAR ≥99%"):
            row["scope"] = "QCE · Class of " + str(year)
            scope = row["scope"]
        if key == "perth_college" and metric == "ATAR ≥99人":
            scope = row["scope"] = "WACE · Class of " + str(year)
        if re.fullmatch(r"wa\d{4}", key):
            row.update(source="WA Department of Education · Schools Online", kind="official")
        if key == "perth":
            row.update(source="The West Australian · Perth Modern School 转引", kind="third_party_rank")
        validate(row)
        prior = {r[0] for r in c.execute("""select f.value from facts f join batches b on f.batch=b.id
            where f.school=? and f.year=? and f.scope=? and f.metric=? and f.issue=''
            and (b.status in ('Pending','Approved') or f.id in (select id from visible))""",
            (sid, year, scope, metric))}
        if prior and prior != {value}:
            return "Blocked", f"{metric} 与已有记录不同，需复核。证据 {digest}", None
        from .cohorts import upgraded
        if not prior or upgraded(c,row,key):
            rows.append(row)
    if not rows:
        return "Checked", "无实质变更", None
    payload = json.dumps(rows, sort_keys=True, ensure_ascii=False).encode()
    bid, _ = stage(c, f"school-{key}-{year}.json", payload, "school-pages")
    status = c.execute("select status from batches where id=?", (bid,)).fetchone()[0]
    if status != "Pending":
        return "Blocked", "已有批次 "+status, bid
    return "Checked", f"待审批次 {bid}", bid


def consume(c, root=None):
    from .intake import next_due
    folder = (ROOT if root is None else root).parent / "public"
    path = folder / "school-receipt.json"
    if not path.is_file() or path.resolve() != path:
        return
    if path.stat().st_size > 1000000:
        raise ValueError("采集回执过大")
    allowed = set(targets(date.today(), True))
    for item in json.loads(path.read_text()):
        key, year, url = item["site"], item["year"], item["url"]
        if (key, year, url) not in allowed:
            raise ValueError("来源或年度不符")
        stamp = item["stamp"]
        datetime.fromisoformat(stamp)
        label = f"{url} · {year}"
        if c.execute("select 1 from runs where source=? and stamp=?", (label, stamp)).fetchone():
            continue
        try:
            status, detail, bid = import_page(c, item, folder, root)
        except (ValueError, KeyError, OSError, etree.LxmlError) as exc:
            status, detail, bid = "Failed", str(exc)[:240], None
        with c:
            c.execute("insert into runs values(NULL,?,?,?,?,?,?,?)",
                      (label, SITES[key][0], stamp, reported_due(item,next_due(date.today())), status, detail, bid))
        print(key, year, status, detail)
