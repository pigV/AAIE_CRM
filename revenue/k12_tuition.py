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


def resolve_annual_tuition(connection, school_id, year, year_level):
    grade = _grade_span(year_level)
    if grade is None or grade[0] != grade[1]:
        return {"status": "grade_required"}
    candidates = {"official_school_website": [], "manual": []}
    for fee_id, source, url, level, amount, revision in connection.execute(
        """SELECT id,source_type,source_url,year_level,amount,updated_at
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
        if cents:
            candidates[source].append({"status": "resolved", "cents": cents, "source_url": url,
                                       "source_type": source, "fee_id": fee_id, "revision": revision})

    for choices in candidates.values():
        if not choices:
            continue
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
