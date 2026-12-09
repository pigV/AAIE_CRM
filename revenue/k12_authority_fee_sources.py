"""Recognize dated, standard international tuition from education authorities."""

import json
import re

from revenue.money import aud_cents


AUTHORITY_URLS = {
    "VIC": "https://www.study.vic.gov.au/en/international-student-program/support-and-payments/school-fees",
}
GRADE_NAMES = ("Prep / Foundation", *(f"Year {grade}" for grade in range(1, 13)))
VIC_SPECIAL_SCHOOL = re.compile(r"\b(?:Victorian College of (?:the )?Arts|VCASS)\b", re.I)
MONEY = r"\$([0-9]{1,3}(?:,[0-9]{3})*|[0-9]+)(?:\.([0-9]{2}))?"
DASH = r"\s*[-–—]\s*"
VIC_HEADING = re.compile(r"\bSchool Fees\s+(20\d{2})\b", re.I)
VIC_TABLE = re.compile(
    r"\bStandard Tuition Fees\s+School level\s+Grade / Year Level\s+Annual Fee \(AUD\)\s+(.*?)"
    r"\s+Non[-–]Tuition Fees\b", re.I)
VIC_PRIMARY = rf"Primary Prep{DASH}Grade 6 {MONEY}"
VIC_SECONDARY = rf"Junior Secondary Years 7{DASH}10 {MONEY} Senior Secondary Years 11{DASH}12 {MONEY}"
VIC_ROWS = re.compile(
    rf"{VIC_PRIMARY} {VIC_SECONDARY} Victorian College of the Arts Secondary School {VIC_SECONDARY}", re.I)


def parse_vic_fee(text, year):
    """Read both programs from the authority's own separately identified rows."""
    text = " ".join(text.split())
    if set(VIC_HEADING.findall(text)) != {str(year)}:
        return {}
    tables = VIC_TABLE.findall(text)
    match = VIC_ROWS.fullmatch(tables[0]) if len(tables) == 1 else None
    if not match:
        return {}
    groups = match.groups()
    primary, junior, senior, arts_junior, arts_senior = [
        aud_cents(dollars.replace(",", "") + "." + (cents or "00"))
        for dollars, cents in zip(groups[::2], groups[1::2])
    ]
    if min(primary, junior, senior, arts_junior, arts_senior) <= 0:
        return {}
    return {
        "standard": dict(zip(GRADE_NAMES, [primary] * 7 + [junior] * 4 + [senior] * 2)),
        "arts": dict(zip(GRADE_NAMES[7:], [arts_junior] * 4 + [arts_senior] * 2)),
    }


def school_authority_programs(db, configured, assignments, active_states):
    """Limit shared fees to the reviewed cohort and enrolled year levels."""
    if not configured or "VIC" not in active_states:
        return {}
    approved = configured.get("VIC", set())
    result = {}
    for school, name, raw_grades in db.execute(
        "SELECT id,school_name,accepted_international_year_levels FROM schools WHERE deleted_at IS NULL"
    ):
        if school not in approved or assignments.get(school) != ("public", "VIC"):
            continue
        try:
            grades = json.loads(raw_grades or "[]")
        except (TypeError, ValueError):
            continue
        if not isinstance(grades, list) or not grades or any(grade not in GRADE_NAMES for grade in grades):
            continue
        program = "arts" if VIC_SPECIAL_SCHOOL.search(name) else "standard"
        result[school] = (AUTHORITY_URLS["VIC"], program, grades)
    return result
