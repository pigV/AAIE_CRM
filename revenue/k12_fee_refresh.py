"""Scheduled refresh of explicitly identified official international fee tables."""
from datetime import date
from hashlib import sha256
from contextlib import nullcontext
import json
import re

from revenue.k12_authority_fee_sources import AUTHORITY_URLS, parse_vic_fee, school_authority_programs
from revenue.k12_school_fee_discovery import LANDINGS, PublishedFeeDocument, school_matches_landing
from revenue.money import aud_cents
from revenue.state_school_commission import DISCARDED_CONTRACT_UPLOAD, school_commission_assignment

SOURCE_NAME = "K12 annual official commission tuition"
ACTION = "k12_annual_tuition_refreshed"
HEADING = re.compile(
    r"(?:Scale of fees for overseas students for\s+(20\d{2})|"
    r"(20\d{2})\s+international (?:student fees|tuition)|"
    r"international (?:student fees|tuition)\s+(20\d{2}))", re.I
)


PENINSULA_TITLE = re.compile(r"FEE STATEMENT\s+(20\d{2})\s+INTERNATIONAL STUDENTS\b", re.I)
PENINSULA_YEAR = re.compile(r"Tuition fees for International Students in\s+(20\d{2})\s+are:", re.I)
PENINSULA_TABLE = re.compile(
    r"^Year Level\s+Annual Tuition\s+Annual\s+Compulsory\s+Charges\*{0,2}"
    r"\s+Total\s+Instalments\s+x\s*2[ \t]*$", re.I | re.M)
TOORAK_TITLE = re.compile(r"INTERNATIONAL STUDENT\s+FEES AND CHARGES\s+(20\d{2})\b", re.I)
TOORAK_TABLE = re.compile(
    r"^Year Level\s+Tuition\s+Resource\s*&\s*Activity\s+Levy"
    r"\s+Annual\s+Charges\s+x\s*2\s+Instalments[ \t]*$", re.I | re.M)
MONEY = r"\$([0-9]{1,3}(?:,[0-9]{3})*|[0-9]+)(?:\.([0-9]{2}))?"
FEE_ROW = re.compile(r"(?:Year[ \t]+)?([0-9]{1,2})[ \t]+" + r"[ \t]+".join([MONEY] * 4), re.I)


def december_window(today):
    if today.month != 12:
        return None
    day = ((today.day - 1) // 7) * 7 + 1
    return today.year + 1, date(today.year, 12, day).isoformat()


def _published_pdf_rows(text, year, title, header, grades, table_year=None):
    if title.findall(text) != [str(year)]:
        return {}
    tables = list(header.finditer(text))
    if len(tables) != 1:
        return {}
    section = tables[0]
    if table_year is not None and table_year.findall(text[:section.start()]) != [str(year)]:
        return {}
    lines = [line for line in text[section.end():].splitlines() if line]
    rows = {}
    for grade, line in zip(grades, lines):
        match = FEE_ROW.fullmatch(line)
        if match is None or int(match[1]) != grade:
            return {}
        tuition, levy, total, _ = [
            aud_cents(dollars.replace(",", "") + "." + (cents or "00"))
            for dollars, cents in zip(match.groups()[1::2], match.groups()[2::2])
        ]
        if tuition <= 0 or tuition + levy != total:
            return {}
        rows[f"Year {grade}"] = tuition
    if len(rows) != len(grades) or (
        len(lines) > len(grades) and re.match(r"(?:Year\s+)?\d+\s+\$", lines[len(grades)], re.I)
    ):
        return {}
    return rows


def parse_annual_fee(text, year):
    """Only accept an explicit year, named international section and paired values."""
    text = "\n".join(line.strip() for line in text.splitlines())
    if PENINSULA_TITLE.search(text):
        return _published_pdf_rows(text, year, PENINSULA_TITLE, PENINSULA_TABLE, range(7, 13), PENINSULA_YEAR)
    if TOORAK_TITLE.search(text):
        return _published_pdf_rows(text, year, TOORAK_TITLE, TOORAK_TABLE, range(5, 13))
    text = " ".join(text.split())
    headings = list(HEADING.finditer(text))
    rows = {}
    for index, match in enumerate(headings):
        if str(year) not in match.groups():
            continue
        section = text[match.end():headings[index+1].start() if index+1 < len(headings) else None]
        table = re.search(
            r"Year Level\s+(.*?)\s+Annual Tuition Fee\s+(.*?)"
            r"(?:\s+(?:Additional|Annual Total|Term Billing|Refer to|Download)\b|$)",
            section, re.I)
        if not table:
            continue
        grades = re.findall(r"Year\s+(?:1[0-2]|[1-9])\b|Prep(?:aratory)?\b|Foundation\b", table[1], re.I)
        amounts = re.findall(r"(?:AUD\s*\$?|A\$|\$)\s*([0-9][0-9,]*(?:\.\d{1,2})?)", table[2], re.I)
        if not grades or len(grades) != len(amounts) or not re.fullmatch(
            r"(?:\s*(?:Year\s+(?:1[0-2]|[1-9])|Prep(?:aratory)?|Foundation)\s*)+", table[1], re.I
        ):
            return {}
        for grade, amount in zip(grades, amounts):
            grade = "Year " + grade.split()[-1] if grade.lower().startswith("year") else "Prep / Foundation"
            cents = aud_cents(amount.replace(",", ""))
            if cents <= 0 or (grade in rows and rows[grade] != cents):
                return {}
            rows[grade] = cents
    return rows


def _contracted_schools(db, year, simulation):
    start, end = f"{year}-01-01", f"{year}-12-31"
    result = {row[0] for row in db.execute(
        """SELECT DISTINCT l.school_id FROM revenue_contract_versions v
             JOIN revenue_contract_groups g ON g.id=v.contract_group_id
             JOIN revenue_entity_provider_links l ON l.revenue_entity_id=g.revenue_entity_id
             WHERE v.status='active' AND g.contract_kind='direct_commission' AND l.school_id IS NOT NULL
               AND l.effective_to IS NULL AND v.effective_from<=? AND (v.effective_to IS NULL OR v.effective_to>=?)""",
        (end, start),
    )}
    states = set()
    for raw, in db.execute(
        """SELECT a.after_json FROM revenue_audit_events a JOIN revenue_rule_snapshots s ON s.uid=a.aggregate_uid
             JOIN revenue_documents d ON d.uid=s.source_rule_uid
            WHERE a.action='institution_commission_terms_confirmed' AND d.document_kind='school_commission_signed_contract'
              AND json_extract(s.canonical_json,'$.pilot_simulation')=?
              AND NOT EXISTS (SELECT 1 FROM revenue_audit_events discarded
                              WHERE discarded.action=? AND discarded.aggregate_uid=s.uid)
              AND a.id=(SELECT max(b.id) FROM revenue_audit_events b WHERE b.action=a.action AND b.aggregate_uid=a.aggregate_uid)""",
        (int(simulation), DISCARDED_CONTRACT_UPLOAD),
    ):
        payload = json.loads(raw)
        if payload["start"] > end or payload["end"] < start:
            continue
        kind, key = payload["target"]
        if kind == "school":
            result.add(key)
        elif kind == "authority":
            states.add(key)
    assignments = school_commission_assignment(db)
    schools = (result & assignments.keys()) | {sid for sid, (sector, state) in assignments.items()
                                             if sector == "public" and state in states}
    return schools, assignments, states


def contracted_school_ids(db, today, year, simulation):
    return _contracted_schools(db, year, simulation)[0]


def _fee_sources(connection, year, sources, simulation, authority_schools):
    school_ids, assignments, active_states = _contracted_schools(connection, year, simulation)
    programs = school_authority_programs(connection, authority_schools, assignments, active_states)
    names = {}
    if any(url in LANDINGS for url in sources.values()):
        names = dict(connection.execute("SELECT id,school_name FROM schools"))
    direct_sources = {
        school: url for school, url in sources.items()
        if url not in AUTHORITY_URLS.values() and (
            url not in LANDINGS
            or (assignments.get(school) == ("private", "VIC") and school_matches_landing(url, names.get(school, "")))
        )
    }
    selected = {school: programs[school] for school in school_ids & programs.keys()}
    selected.update({school: (direct_sources[school], "direct", ()) for school in school_ids & direct_sources.keys()})
    return selected


def _read_publication(source, year, program, fetch):
    try:
        document = fetch(source)
        if isinstance(document, PublishedFeeDocument):
            content, publication_url = document.text, document.source_url
        else:
            content, publication_url = document, source
        published = parse_vic_fee(content, year) if program != "direct" else {"direct": parse_annual_fee(content, year)}
        return publication_url, sha256(content.encode()).hexdigest(), published
    except (OSError, ValueError):
        return source, None, {}


def _select_grades(published, program, grades):
    rows = published.get(program, {})
    if program == "direct":
        return rows
    return {grade: rows[grade] for grade in grades} if all(grade in rows for grade in grades) else {}


def _refresh_status(evidence, rows):
    if evidence is None:
        return "fetch_failed"
    return "updated" if rows else "pending_publication"


def _save_fee_rows(repo, school, year, publication_url, evidence, rows):
    stamp = repo.now()
    changed = 0
    for grade, cents in rows.items():
        amount = f"{cents // 100}.{cents % 100:02d}"
        existing = repo.connection.execute(
            """SELECT id, amount FROM school_fees WHERE school_id=? AND source_name=? AND fee_year=?
               AND year_level=? AND review_status='Confirmed' ORDER BY id DESC""",
            (school,SOURCE_NAME,str(year),grade),
        ).fetchall()
        if len(existing) == 1 and existing[0][1] == amount:
            continue
        for row in existing:
            repo.connection.execute("UPDATE school_fees SET review_status='Superseded' WHERE id=?", (row[0],))
        repo.connection.execute(
            """INSERT INTO school_fees(school_id,source_name,source_type,source_url,fetched_at,review_status,
                  fee_type,year_level,amount,currency,fee_year,notes,created_at,updated_at)
               VALUES(?,?,'official_school_website',?,?,'Confirmed','Tuition',?,?,'AUD',?,?,?,?)""",
            (school,SOURCE_NAME,publication_url,stamp,grade,amount,str(year),evidence,stamp,stamp),
        )
        changed += 1
    return changed


def refresh_school_on_demand(repo, *, school_id, year, sources, fetch, actor, simulation,
                             authority_schools=None, request_id, allow_write=nullcontext):
    """Refresh an explicit school and fee year without the December schedule."""
    def current_source():
        return _fee_sources(repo.connection, year, sources, simulation, authority_schools).get(school_id)

    selected = current_source()
    if selected is None:
        return {"status": "missing_source", "grade_count": 0, "changed_count": 0}
    source, program, grades = selected
    url, evidence, published = _read_publication(source, year, program, fetch)
    rows = _select_grades(published, program, grades)

    def operation():
        if current_source() != selected:
            return {"uid": scope, "status": "missing_source", "grade_count": 0, "changed_count": 0}
        changed = _save_fee_rows(repo, school_id, year, url, evidence, rows)
        status = "unchanged" if rows and not changed else _refresh_status(evidence, rows)
        return {"uid": scope, "status": status, "year": year, "school_id": school_id,
                "source_url": url, "grade_count": len(rows), "changed_count": changed}

    scope = f"{int(simulation)}:{school_id}:{year}"
    with allow_write(), repo.fee_write_transaction():
        return repo.command(
            idempotency_key=f"k12-tuition-manual:{request_id}", command_type="k12_manual_tuition_refreshed",
            aggregate_type="k12_annual_tuition", payload={"group": scope, "actor": actor},
            actor_user_id=actor, operation=operation,
        )


def refresh(repo, *, today, sources, fetch, actor, simulation, authority_schools=None, allow_write=nullcontext):
    """One attempt per school per December week; reuse published rows and keep fallback."""
    window = december_window(today)
    if not window:
        return []
    year, slot = window
    selected = _fee_sources(repo.connection, year, sources, simulation, authority_schools)
    results = []
    parsed_sources = {}
    for school, (source, program, grades) in sorted(selected.items()):
        group = f"{int(simulation)}:{school}:{year}"
        history = repo.connection.execute(
            "SELECT after_json FROM revenue_audit_events WHERE action=? AND aggregate_uid=? ORDER BY id DESC",
            (ACTION, group),
        ).fetchall()
        prior = [json.loads(row[0]) for row in history]
        if any(row["slot"] == slot or row["status"] == "updated" for row in prior):
            continue
        if source not in parsed_sources:
            parsed_sources[source] = _read_publication(source, year, program, fetch)
        publication_url, evidence, published = parsed_sources[source]
        rows = _select_grades(published, program, grades)
        status = _refresh_status(evidence, rows)
        value = {"uid":group,"slot":slot,"year":year,"school_id":school,"source_url":publication_url,
                 "status":status,"grade_count":len(rows)}
        def operation():
            _save_fee_rows(repo, school, year, publication_url, evidence, rows)
            return value

        with allow_write(), repo.fee_write_transaction():
            results.append(repo.command(idempotency_key=f"{ACTION}:{group}:{slot}", command_type=ACTION,
                aggregate_type="k12_annual_tuition", payload={"group":group,"slot":slot,"url":source},
                actor_user_id=actor, operation=operation))
    return results


def pending_fee_sources(db, *, today, simulation):
    """Return unresolved sources for the same eligible December cohort."""
    year = today.year + 1 if today.month == 12 else today.year
    eligible = contracted_school_ids(db, today, year, simulation)
    if not eligible:
        return []
    history = db.execute(
        """SELECT after_json FROM revenue_audit_events
            WHERE action=? AND aggregate_uid LIKE ?
            ORDER BY id""",
        (ACTION, f"{int(simulation)}:%:{year}"),
    )
    latest = {value["school_id"]: value for raw, in history if (value := json.loads(raw))}
    notices = []
    for school, name in db.execute(
        "SELECT id,school_name FROM schools WHERE deleted_at IS NULL ORDER BY school_name,id"
    ):
        if school not in eligible:
            continue
        value = latest.get(school, {"school_id": school, "year": year, "status": "missing_source"})
        if value["status"] != "updated":
            notices.append({**value, "school": name})
    return notices
