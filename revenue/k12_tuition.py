"""Resolve annual international tuition for one school, year and grade."""
import re

from revenue.money import aud_cents


def _grade_span(value):
    text = str(value or "").strip()
    if re.fullmatch(r"(?:prep(?:aratory)?|foundation|kindergarten|prep / foundation)", text, re.I):
        return 0, 0
    match = re.fullmatch(r"years?\s*(1[0-2]|[1-9])(?:\s*(?:[-–—]|to)\s*(?:year\s*)?(1[0-2]|[1-9]))?", text, re.I)
    if not match:
        return None
    return int(match[1]), int(match[2] or match[1])


def _amount(value):
    cleaned = str(value or "").strip().replace(",", "").removeprefix("A$").removeprefix("$")
    try:
        return aud_cents(cleaned)
    except ValueError:
        return 0


def _published_scope(connection, record_id, school_id, year, level, cents, campus):
    """Validate the period and campus of a published private-school fee item."""
    items = connection.execute(
        """SELECT i.campus,i.amount_period,i.amount,i.amount_text
             FROM school_international_fee_items i
             JOIN school_international_fee_records r ON r.id=i.fee_record_id
            WHERE r.id=? AND r.school_id=? AND r.fee_year=? AND r.verification_status='verified'
              AND i.fee_category='tuition' AND i.year_level=? AND coalesce(i.currency,'AUD')='AUD'""",
        (record_id, school_id, str(year), level),
    ).fetchall()
    annual = [value or "" for value,period,amount,label in items
              if _amount(label or amount)==cents and period=="annual"]
    if not annual:
        return "period_required"
    def normalize(text):
        return re.sub(r"[^\w]", "", text.casefold())

    if campus and any(value and normalize(value)==normalize(campus) for value in annual):
        return "exact_campus"
    if any(not value.strip() for value in annual):
        return "whole_school"
    return "campus_required"


def resolve_annual_tuition(connection, school_id, year, year_level, *, campus=None):
    grade = _grade_span(year_level)
    if grade is None or grade[0] != grade[1]:
        return {"status": "grade_required"}
    candidates = {"official_school_website": [], "manual": []}
    unresolved = set()
    columns = {row[1] for row in connection.execute("PRAGMA table_info(school_fees)")}
    provenance_column = "notes" if "notes" in columns else "NULL"
    for fee_id, source, url, level, amount, revision, notes in connection.execute(
        f"""SELECT id,source_type,source_url,year_level,amount,updated_at,{provenance_column}
             FROM school_fees
            WHERE school_id=? AND fee_year=? AND currency='AUD' AND review_status='Confirmed'
              AND source_type IN ('official_school_website','manual')
              AND fee_type IN ('Tuition','International Student Fee')
            ORDER BY id DESC""", (school_id, str(year)),
    ):
        span = _grade_span(level)
        if not span or not span[0] <= grade[0] <= span[1]:
            continue
        if source == "official_school_website" and not (url or "").startswith(("https://", "http://")):
            continue
        cents = _amount(amount)
        if not cents:
            continue
        provenance = re.match(r"Published from international fee record #(\d+);", notes or "")
        specificity = "whole_school"
        if provenance:
            specificity = _published_scope(connection,int(provenance[1]),school_id,year,level,cents,campus)
            if specificity in ("campus_required","period_required"):
                unresolved.add(specificity)
                continue
        candidates[source].append({"status":"resolved","cents":cents,"source_url":url,
                                   "source_type":source,"fee_id":fee_id,"revision":revision,
                                   "campus":campus if specificity=="exact_campus" else None})

    for source, choices in candidates.items():
        if not choices:
            if source=="official_school_website" and unresolved:
                return {"status":"campus_required" if "campus_required" in unresolved else "period_required"}
            continue
        exact = [row for row in choices if row["campus"]]
        if exact:
            choices = exact
        elif not campus and "campus_required" in unresolved:
            return {"status":"campus_required"}
        if len({row["cents"] for row in choices}) > 1:
            return {"status": "conflict"}
        return choices[0]
    school = connection.execute(
        """SELECT international_tuition_fee_year_level,international_tuition_fee_amount,updated_at
             FROM schools WHERE id=? AND international_tuition_fee_year=?
              AND international_tuition_fee_currency='AUD'""", (school_id, str(year)),
    ).fetchone()
    if school:
        span = _grade_span(school[0])
        cents = _amount(school[1])
        if span and span[0] <= grade[0] <= span[1] and cents:
            return {"status": "resolved", "cents": cents, "source_url": None,
                    "source_type": "manual", "fee_id": None, "revision": school[2]}
    return {"status": "missing"}
