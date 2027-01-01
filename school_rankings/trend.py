"""Pure parser for licensed Year 12 Compare/Trend tables, with no app dependency."""
import re
from lxml import html

YEAR12_COMPARE_URLS = {
    "VIC": "https://bettereducation.com.au/CompareSchools/year_12/vic/compare_vce_school_ranking.aspx",
    "NSW": "https://bettereducation.com.au/CompareSchools/year_12/nsw/compare_secondary_schools_by_hsc.aspx",
    "QLD": "https://bettereducation.com.au/CompareSchools/year_12/qld/compare_qld_yr12_school_ranking.aspx",
    "WA": "https://bettereducation.com.au/CompareSchools/year_12/wa/compare_wace_school_ranking.aspx",
}
YEAR12_RANKING_SYSTEMS = {"VIC":"VCE", "NSW":"HSC", "QLD":"QCE", "WA":"WACE"}


def trends(text, last_year):
    doc = html.fromstring(text, parser=html.HTMLParser(no_network=True))
    for table in doc.xpath("//table"):
        rows = table.xpath("./tr|./thead/tr|./tbody/tr")
        if len(rows) < 2:
            continue
        def cells(row):
            return [" ".join(c.text_content().split()) for c in row.xpath("./th|./td")]
        keys = [re.sub("[^a-z0-9]", "", h.lower()) for h in cells(rows[0])]
        rank = "bettereducationrank" if "bettereducationrank" in keys else "rank"
        if keys.count(rank) != 1 or keys.count("year") != 1:
            continue
        for row in rows[1:]:
            data = dict(zip(keys, cells(row)))
            year = data.get("year", "")
            if re.fullmatch(r"20[0-9]{2}", year) and int(year) <= last_year and data.get(rank):
                yield dict(data_year=year, bettereducation_rank=data[rank],
                           source_school_name=data.get("schoolname") or data.get("school",""))
