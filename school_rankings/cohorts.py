"""Official school announcements with distinct denominators and evidence upgrades."""
import re

SCHOOLS = {"blackfriars","hamilton","pembroke","pulteney","pac_adelaide","sthildas_qld","stmarks_wa"}


def extract_release(key, year, title, body):
    """Return None to use the existing parser for older formats."""
    if key not in SCHOOLS or year < 2026:
        return None
    if set(re.findall(r"\b20\d\d\b", title)) != {str(year)}:
        return {}
    text = body.replace("’", "'")
    values = {}

    def capture(pattern, *keys):
        matches = list(re.finditer(pattern, text))
        if len(matches) > 1:
            raise ValueError("统计语句不唯一")
        if matches:
            for k, raw in zip(keys, matches[0].groups(), strict=True):
                values[k] = float(raw)

    score = r"(?<![\d.])(\d{1,2}(?:\.\d{1,3})?)(?!\d|\.\d|%)"
    pct = r"(?<![\d.])(\d{1,3}(?:\.\d+)?)%"
    if key == "stmarks_wa":
        if "st marks anglican community school" not in title or f"{year} academic results" not in text:
            return {}
        capture("median ATAR of "+score+r"\s*, with one of our students achieving our highest score of "+score,
                "Median ATAR", "Highest ATAR")
        for threshold in (95,90,80):
            capture(rf"\b{threshold}\.0 and above \(top {100-threshold}% of all students in WA\) "+pct,
                    f"ATAR ≥{threshold}%")
    elif key == "sthildas_qld":
        if "St Hilda's School" not in text or f"Class of {year}" not in text:
            return {}
        capture(rf"The Class of {year} achieved a median ATAR of " + score, "Median ATAR")
        capture("Across the cohort, "+pct+" achieved an ATAR of 99 or above, "+pct+
                " achieved 95 or above, "+pct+" achieved 90 or above and "+pct+" achieved 80 or above",
                "ATAR ≥99%", "ATAR ≥95%", "ATAR ≥90%", "ATAR ≥80%")
        # Names and boarding-only results cannot establish the school maximum.
    elif key == "pac_adelaide":
        if "prince alfred college" not in title:
            return {}
        capture("both achieved a perfect ATAR of (99\\.95)\\b", "Highest ATAR")
        capture("overall results can be summarised as follows: "+pct+" of students received an ATAR of 99\\+ "+
                pct+" of students received an ATAR of 95\\+ "+pct+
                " of students received an ATAR of 90\\+ Overall Median ATAR "+score,
                "ATAR ≥99%", "ATAR ≥95%", "ATAR ≥90%", "Median ATAR")
    elif key == "blackfriars":
        if "Blackfriars Priory School" not in body or "following adjustments" in text.casefold():
            return {}
        capture("Average ATAR "+score+" Median ATAR "+score, "Average ATAR","Median ATAR")
        capture(rf"{year} Dux [^.]+? with an ATAR of "+score, "Highest ATAR")
        capture(pct+" SACE completion", "SACE completion")
        if text.count("Five students with 99+ ATARs")==1:
            values["ATAR ≥99人"] = 5
    elif key == "pembroke":
        if "pembroke school" not in title:
            return {}
        capture("Top ATAR [–-] "+score, "Highest ATAR")
        capture(r"(\d+) students achieved an ATAR ranking in the top 1% nationally \(ATAR 99\+\), "
                r"with (\d+) students in the top 5% \(ATAR 95\+\) and (\d+) students in the top 10% \(ATAR 90\+\)",
                "ATAR ≥99人", "ATAR ≥95人", "ATAR ≥90人")
    elif key == "pulteney":
        if "pulteney grammar school" not in title or f"Class of {year}" not in text:
            return {}
        capture("With a median ATAR of "+score+"\\s*,?\\s*"+pct+" of students achieving an ATAR of 90 or above",
                "Median ATAR", "ATAR ≥90%")
        capture(rf"our {year} Dux, [^.]+?who achieved an exceptional ATAR of "+score, "Highest ATAR")
        if values and "every student successfully completing their SACE" in text:
            values["SACE completion"] = 100
    elif key == "hamilton":
        if "hamilton secondary college" not in title or f"Class of {year}" not in text:
            return {}
        capture("Hamilton's highest ATAR score of "+score, "Highest ATAR")
        capture(pct+" SACE completion rate", "SACE completion")
    rates = [values[f"ATAR ≥{x}%"] for x in (99,95,90,80) if f"ATAR ≥{x}%" in values]
    if rates != sorted(rates) or values.get("Median ATAR",0)>values.get("Highest ATAR",99.95):
        raise ValueError("校级成绩分段或最高分不一致")
    return values


def upgraded(c, row, key):
    if key not in SCHOOLS or int(row["year"]) < 2026:
        return False
    records = c.execute("""select f.edition, b.status, f.url,
        exists(select 1 from events e where e.batch=b.id and e.action like '%待确认%')
        from facts f join batches b on f.batch=b.id
        where f.school=:school_id and f.year=:year and f.metric=:metric and f.scope=:scope
        and f.source=:source and f.issue='' and (b.status in ('Pending','Approved')
        or f.id in (select id from visible)) order by f.id desc""", row).fetchall()
    return bool(records) and all(tuple(r)==("provisional","Pending",row["url"],0) for r in records)
