"""Read-only reporting over recorded Revenue fees, claims and cash allocations."""

from collections import defaultdict
from urllib.parse import quote

from dashboard_business_time import business_date_iso
from revenue.claim_eligibility import ClaimEligibilityResolver
from revenue.read_models import RevenueReadModels
from revenue.repository import RevenueRepository
from revenue.visa_fee_policy import VISA_FEE_KINDS


def _records(connection, sql, parameters=()):
    cursor = connection.execute(sql, parameters)
    fields = [field[0] for field in cursor.description]
    return [dict(zip(fields, row)) for row in cursor]


def _case_url(uid, section=""):
    return f"/revenue/cases/{quote(str(uid), safe='')}{section}"


def _school_key(school):
    return " ".join(school.split()).casefold()


def _guardian_fees(connection, students, guardian_rows, tables):
    grants = {
        (str(row["student_id"]), str(row["source_id"])): row for row in guardian_rows
        if row["student_id"] in students and row.get("metric") == "guardian"
    }
    if not grants:
        return []

    milestones = [code for code, kind in VISA_FEE_KINDS.items() if kind == "guardian_590"]
    slots = ",".join("?" for _ in milestones)
    fee_links = """
        SELECT f.id fee_id, CASE
                  WHEN json_type(item.value,'$.visa_case_id') IN ('integer','text')
                  THEN CAST(json_extract(item.value,'$.visa_case_id') AS TEXT)
               END visa_case_id
          FROM revenue_fee_items f
          JOIN revenue_rule_snapshots s ON s.id=f.rule_snapshot_id
          JOIN json_each(s.canonical_json,'$.items') item
            ON json_extract(item.value,'$.milestone_code')=f.milestone_code
          WHERE json_extract(item.value,'$.visa_case_id') IS NOT NULL
    """
    if "revenue_fee_item_visa_links" in tables:
        fee_links += """
            UNION
            SELECT link.fee_item_id,CAST(link.visa_case_id AS TEXT)
              FROM revenue_fee_item_visa_links link
              JOIN revenue_fee_items f ON f.id=link.fee_item_id
               AND f.commercial_case_id=link.commercial_case_id
        """
    if "revenue_confirmed_guardian_fee_cases" in tables:
        fee_links += """
            UNION
            SELECT fee_item_id,CAST(visa_case_id AS TEXT) FROM revenue_confirmed_guardian_fee_cases
        """
    fees = []
    if "student_id" in {row[1] for row in connection.execute("PRAGMA table_info(visa_cases)")}:
        fees = _records(connection, f"""
            WITH links AS ({fee_links})
            SELECT f.*, cc.uid case_uid, links.visa_case_id,
                   (SELECT COUNT(DISTINCT other.visa_case_id)
                      FROM links other WHERE other.fee_id=f.id) link_count
              FROM revenue_fee_items f
              JOIN revenue_commercial_cases cc
                ON cc.id=f.commercial_case_id AND cc.student_id=f.student_id
              JOIN links ON links.fee_id=f.id
              JOIN visa_cases v
                ON CAST(v.id AS TEXT)=links.visa_case_id AND v.student_id=f.student_id
               AND v.application_cycle_id=cc.application_cycle_id
             WHERE f.status<>'cancelled' AND f.milestone_code IN ({slots})
             ORDER BY f.id
        """, milestones)

    fees_by_grant = defaultdict(list)
    for fee in fees:
        grant_key = (str(fee["student_id"]), fee["visa_case_id"])
        if grant_key in grants:
            fees_by_grant[grant_key].append(fee)

    receipts = defaultdict(dict)
    if fees_by_grant and "revenue_client_payment_allocations" in tables:
        if "revenue_client_cash_movements" in tables:
            cash = """
                SELECT fee_item_id,currency_code,SUM(actual_cents) received_cents
                  FROM revenue_client_cash_movements
                 WHERE movement_kind='receipt' GROUP BY fee_item_id,currency_code
            """
        else:
            cash = """
                SELECT a.fee_item_id,p.currency_code,SUM(p.amount_cents) received_cents
                  FROM revenue_client_payment_allocations a
                  JOIN revenue_payments p ON p.id=a.payment_id
                 WHERE p.status='confirmed' AND p.payment_direction='received'
                   AND p.counterparty_kind='client' GROUP BY a.fee_item_id,p.currency_code
            """
        fee_ids = {fee["id"] for matches in fees_by_grant.values() for fee in matches}
        for entry in _records(connection, cash):
            if entry["fee_item_id"] in fee_ids:
                receipts[entry["fee_item_id"]][entry["currency_code"]] = entry["received_cents"]

    result = []
    for key, grant in grants.items():
        matches = fees_by_grant[key]
        if len(matches) != 1 or matches[0]["link_count"] != 1:
            result.append({
                **grant, "metric": "guardian_fees", "source_id": f"case:{key[1]}",
                "amount_cents": None, "currency": "",
                "issue": "590 收费记录或关联有冲突" if matches else "缺少可核实的 590 收费关联",
            })
            continue
        fee = matches[0]
        currency = fee["currency_code"]
        result.append({
            **grant, "metric": "guardian_fees", "source_id": fee["uid"],
            "href": _case_url(fee["case_uid"], "/billing") + "?item=" + quote(fee["uid"], safe=""),
            "label": fee["description"], "status": "已确认收费",
            "currency": currency, "amount_cents": fee["gross_cents"],
            "net_cents": fee["net_cents"], "gst_cents": fee["gst_cents"],
            "received_by_currency": receipts[fee["id"]],
            "received_cents": receipts[fee["id"]].get(currency),
        })
    return result


# Retain the issuing school on the underlying enrolment. The payer may be a
# distinct master agent even where the same student has multiple school records.
def _commission_context(connection, tables, students):
    model = RevenueReadModels(connection)
    context = {}
    component_cache = {}
    for line in _records(connection, """
        SELECT l.id line_id,l.uid line_uid,l.currency_code,l.net_cents,l.gst_cents,l.gross_cents,
               l.status line_status,l.revenue_entity_id,c.uid case_uid,c.student_id,
               e.*, payer.legal_name payer_name,payer.entity_type payer_kind,
               json_extract(s.canonical_json,'$.toorak_forecast') toorak_forecast,
               json_extract(s.canonical_json,'$.school_commission_formal') formal,
               json_extract(s.canonical_json,'$.school_commission_simulation') simulation
          FROM revenue_commission_lines l
          JOIN revenue_rule_snapshots s ON s.id=l.rule_snapshot_id
          JOIN revenue_commercial_cases c ON c.id=l.commercial_case_id
          JOIN revenue_enrolment_components e ON e.id=l.enrolment_component_id
           AND e.commercial_case_id=c.id
          JOIN revenue_entities payer ON payer.id=l.revenue_entity_id
    """):
        if str(line["student_id"]) not in students or line["simulation"]:
            continue
        if line["toorak_forecast"] and not line["formal"]:
            continue
        component_id = line["id"]
        if component_id not in component_cache:
            component_cache[component_id] = _component_school_and_stage(connection, model, tables, line)
        school, stage, _ = component_cache[component_id]
        if not school and line["payer_kind"] in ("school", "higher_education_provider"):
            school = line["payer_name"]
        context[line["line_id"]] = {**line, "school": school, "stage": stage}
    return context


def _component_school_and_stage(connection, model, tables, component):
    kind = component["component_kind"]
    table, source_id, provider_column = (
        ("higher_education_package_segments", component["higher_education_package_segment_id"], "teaching_provider_id")
        if kind == "package_segment" else
        ("higher_education_applications", component["higher_education_application_id"], "provider_id")
    )
    if source_id and table in tables:
        row = connection.execute(f"SELECT * FROM {table} WHERE id=?", (source_id,)).fetchone()
        if row:
            values = dict(row)
            provider = values.get(provider_column)
            school = model._entity_display("higher_education_providers", provider)
            course = str(values.get("course_type") or "").casefold()
            stages = ("higher", course) if course in {"foundation", "bachelor", "postgraduate", "diploma"} else ("higher",)
            return school or "", stages, None

    school = model._component_institution(component)
    if school == "未关联":
        school = ""
    stage = ()
    canonical_schools = {}
    linked_sources = (
        ("student_school_enrolments", component["school_enrolment_id"]),
        ("cycle_final_acceptances", component["final_acceptance_id"]),
    )
    for linked_table, source_id in linked_sources:
        if not source_id or linked_table not in tables:
            continue
        row = connection.execute(f"SELECT * FROM {linked_table} WHERE id=?", (source_id,)).fetchone()
        if row:
            source = dict(row)
            school_id = source.get("school_id")
            canonical = model._entity_display("schools", school_id)
            if school_id is not None:
                canonical_schools[school_id] = str(canonical or "").strip()
            if not (stage and school):
                school = canonical or source.get("school_name_snapshot") or school
                year = source.get("year_level")
                text = str(year or "").casefold().removeprefix("year").strip()
                if text.isdigit() and 1 <= int(text) <= 12:
                    stage = ("primary",) if int(text) <= 6 else ("secondary",)
    identity = None
    if len(canonical_schools) == 1:
        school_id, canonical = next(iter(canonical_schools.items()))
        if canonical:
            identity = school_id, canonical
    return str(school).strip(), stage, identity


def _commission_row(metric, line, amount, currency, day, source_id, label, **extra):
    school = line["school"]
    return {
        "metric": metric, "student_id": str(line["student_id"]),
        "date": business_date_iso(day) or "", "source_id": str(source_id),
        "school": school, "school_key": _school_key(school), "stage": line["stage"],
        "currency": currency, "amount_cents": amount, "label": label,
        "status": {"commission_received": "已到账", "commission_claimed": "已申领",
                   "commission_available": "可申领"}[metric],
        "href": _case_url(line["case_uid"]), "issue": "" if school else "佣金归属学校待核实",
        "payer": line["payer_name"], **extra,
    }


def _issued_claims(connection, lines):
    result = []
    for row in _records(connection, """
        SELECT a.uid allocation_uid,a.claimed_cents,a.claim_id,i.commission_line_id line_id,
               q.claim_date,q.claim_number,q.gross_cents,q.net_cents,q.gst_cents
          FROM revenue_claim_allocations a
          JOIN revenue_claims q ON q.id=a.claim_id AND q.status='issued'
          JOIN revenue_commission_instalments i ON i.id=a.commission_instalment_id
    """):
        line = lines.get(row["line_id"])
        if line is None:
            continue
        tax = ({"net_cents": row["net_cents"], "gst_cents": row["gst_cents"]}
               if row["claimed_cents"] == row["gross_cents"] else {})
        result.append(_commission_row(
            "commission_claimed", line, row["claimed_cents"], line["currency_code"],
            row["claim_date"], row["allocation_uid"], row["claim_number"], **tax,
        ))
    return result


def _available_commission(connection, lines, today):
    result = []
    decisions = {}
    resolver = ClaimEligibilityResolver(connection)
    for row in _records(connection, """
        SELECT i.id,i.uid,i.commission_line_id line_id,i.gross_cents,i.net_cents,i.gst_cents,
               i.academic_period,
               i.eligible_cents-MAX(i.claimed_cents,COALESCE((
                  SELECT SUM(a.claimed_cents) FROM revenue_claim_allocations a
                   JOIN revenue_claims q ON q.id=a.claim_id AND q.status='issued'
                  WHERE a.commission_instalment_id=i.id),0)) available_cents
          FROM revenue_commission_instalments i
         WHERE i.status IN ('eligible','partial') AND i.eligible_cents>i.claimed_cents
    """):
        line = lines.get(row["line_id"])
        if not line or line["line_status"] in {"forecast", "closed"} or line["status"] != "active":
            continue
        available = row["available_cents"]
        if available <= 0:
            continue
        uid = line["line_uid"]
        if uid not in decisions:
            try:
                decisions[uid] = resolver.evaluate(uid, today).eligible
            except (OSError, ValueError):
                decisions[uid] = None
        if decisions[uid] is False:
            continue
        tax = ({"net_cents": row["net_cents"], "gst_cents": row["gst_cents"]}
               if available == row["gross_cents"] else {})
        entry = _commission_row(
            "commission_available", line, available, line["currency_code"],
            today, row["uid"], "未申领佣金", component_period=(line["uid"], row["academic_period"]), **tax,
        )
        if decisions[uid] is None:
            entry.update(amount_cents=None, issue="无法核实申领资格", status="待核实")
        result.append(entry)
    return result


def _allocated_receipts(connection, lines):
    # A claim invoice can only assign the full receipt to a commission line
    # when each of its formal claim allocations identifies that same line.
    receipt_sql = """
        WITH claim_lines AS (
            SELECT q.uid,MIN(i.commission_line_id) line_id
              FROM revenue_claims q
              JOIN revenue_claim_allocations a ON a.claim_id=q.id
              JOIN revenue_commission_instalments i ON i.id=a.commission_instalment_id
             WHERE q.status='issued'
             GROUP BY q.uid HAVING COUNT(DISTINCT i.commission_line_id)=1
        ), agent_items AS (
            SELECT item.uid,s.master_agent_entity_id,MIN(m.commission_line_id) line_id
              FROM revenue_master_agent_statement_items item
              JOIN revenue_master_agent_statements s ON s.id=item.statement_id AND s.status<>'superseded'
              JOIN revenue_statement_matches m ON m.statement_item_id=item.id AND m.match_status='confirmed'
             GROUP BY item.uid,s.master_agent_entity_id
             HAVING COUNT(*)=1
        )
        SELECT a.uid allocation_uid,a.allocated_cents,p.uid payment_uid,p.received_date,
               p.currency_code,p.counterparty_kind,p.revenue_entity_id payer_id,
               COALESCE(a.commission_line_id,cl.line_id,agent.line_id) line_id,
               inv.uid invoice_uid, il.description
          FROM revenue_payment_allocations a
          JOIN revenue_payments p ON p.id=a.payment_id AND p.status='confirmed'
           AND p.payment_direction='received' AND p.counterparty_kind IN ('institution','master_agent')
     LEFT JOIN revenue_invoice_lines il ON il.id=a.invoice_line_id
     LEFT JOIN revenue_invoices inv ON inv.id=il.invoice_id AND inv.status='issued'
     LEFT JOIN claim_lines cl ON il.source_kind='claim' AND cl.uid=il.source_uid
           AND inv.document_kind='direct_commission_invoice' AND p.counterparty_kind='institution'
     LEFT JOIN agent_items agent ON agent.master_agent_entity_id=p.revenue_entity_id
           AND p.counterparty_kind='master_agent' AND (agent.uid=a.statement_item_uid OR (
               il.source_kind='master_agent_statement_item' AND agent.uid=il.source_uid
               AND inv.document_kind='master_agent_invoice'))
         WHERE COALESCE(a.commission_line_id,cl.line_id,agent.line_id) IS NOT NULL
    """
    result = []
    for row in _records(connection, receipt_sql):
        line = lines.get(row["line_id"])
        if not line:
            continue
        if row["counterparty_kind"] == "institution" and row["payer_id"] != line["revenue_entity_id"]:
            continue
        result.append(_commission_row(
            "commission_received", line, row["allocated_cents"], row["currency_code"],
            row["received_date"], row["allocation_uid"], row["description"] or "佣金到账",
        ))
    return result


def _formal_school_invoice_metrics(connection, tables, students, metric):
    # This workflow recognizes the receivable at invoice issuance. Unlike the
    # legacy direct claim path, there is no separate revenue_claims record.
    model = RevenueReadModels(connection)
    matching = _records(connection, """
        SELECT DISTINCT il.id invoice_line_id,il.uid invoice_line_uid,il.description,
               il.gross_cents invoice_amount,il.net_cents invoice_net,il.gst_cents invoice_gst,
               inv.issue_date,inv.currency_code,inv.invoice_number,inv.revenue_entity_id,
               payer.legal_name payer_name,payer.entity_type payer_type,issue.action issue_action,
               c.student_id,c.uid case_uid,
               json_extract(detail.value,'$.school_name') draft_school,e.*
          FROM revenue_invoices inv
          JOIN revenue_documents doc ON doc.id=inv.document_id AND doc.document_kind='school_commission_invoice'
          JOIN revenue_entities payer ON payer.id=inv.revenue_entity_id
          JOIN revenue_audit_events issue ON issue.aggregate_uid=inv.uid
           AND issue.action IN ('institution_commission_invoice_issued','authority_commission_invoice_issued')
           AND json_extract(issue.after_json,'$.simulation')=0
          JOIN revenue_invoice_lines il ON il.invoice_id=inv.id
           AND il.source_kind IN ('institution_draft_line','authority_draft_line')
          JOIN revenue_audit_events draft ON draft.id=(
              SELECT version.id FROM revenue_audit_events version
               WHERE version.aggregate_uid=json_extract(issue.after_json,'$.draft_uid')
                 AND version.action IN ('institution_commission_invoice_draft_created',
                                        'institution_commission_invoice_draft_gst_changed',
                                        'institution_commission_invoice_draft_repreviewed')
                 AND version.id<issue.id
               ORDER BY version.id DESC LIMIT 1
          )
          JOIN json_each(draft.after_json,'$.lines') detail ON json_extract(detail.value,'$.uid')=il.source_uid
          JOIN revenue_enrolment_components e ON e.uid=json_extract(detail.value,'$.component_uid')
          JOIN revenue_commercial_cases c ON c.id=e.commercial_case_id AND c.student_id=il.student_id
         WHERE inv.status='issued' AND inv.document_kind='direct_commission_invoice'
    """)
    invoices = {}
    result = []
    for line in matching:
        if str(line["student_id"]) not in students:
            continue
        school, stage, _ = _component_school_and_stage(connection, model, tables, line)
        if not school or school.startswith(("学校 #", "院校 #")):
            school = line["draft_school"] or school
        if not school and line["issue_action"] == "institution_commission_invoice_issued":
            if line["payer_type"] in {"school", "higher_education_provider"}:
                school = line["payer_name"]
        line.update(school=school, stage=stage)
        invoices[line["invoice_line_id"]] = line
    if metric in {None, "commission_claimed"}:
        for line in invoices.values():
            row = _commission_row(
                "commission_claimed", line, line["invoice_amount"], line["currency_code"],
                line["issue_date"], line["invoice_line_uid"], line["invoice_number"],
                net_cents=line["invoice_net"], gst_cents=line["invoice_gst"],
            )
            row["status"] = "已签发申领发票"
            result.append(row)
    if invoices and metric in {None, "commission_received"}:
        for receipt in _records(connection, """
            SELECT a.uid,a.invoice_line_id,a.allocated_cents,p.received_date,p.currency_code,
                   p.revenue_entity_id
              FROM revenue_payment_allocations a
              JOIN revenue_payments p ON p.id=a.payment_id AND p.status='confirmed'
               AND p.payment_direction='received' AND p.counterparty_kind='institution'
             WHERE a.invoice_line_id IS NOT NULL
        """):
            line = invoices.get(receipt["invoice_line_id"])
            if line and receipt["revenue_entity_id"] == line["revenue_entity_id"]:
                result.append(_commission_row(
                    "commission_received", line, receipt["allocated_cents"], receipt["currency_code"],
                    receipt["received_date"], receipt["uid"], line["description"],
                ))
    return result


def _applied_rcti_payments(payments, due):
    """Attribute recorded cash only up to the commission receivable."""
    remaining = due
    for payment in payments:
        applied = min(remaining, payment["cents"])
        if applied <= 0:
            break
        yield payment["received_on"], payment["uid"], applied
        remaining -= applied


def _rcti_entry(line, statement_id, day, source, amount):
    entry = _commission_row(
        "commission_received", {**line, "payer_name": "维多利亚州教育局"},
        amount, "AUD", day, f"{statement_id}:{line['school']}:{source}", "维州教育局 RCTI 到账",
    )
    entry["href"] = (f"/revenue/vic-rcti/{quote(line['contract_uid'], safe='')}"
                     f"/{quote(statement_id, safe='')}")
    return entry


def _rcti_receipts(connection, tables, students):
    """Report verified cash without inferring a partial allocation to students."""
    model = RevenueReadModels(connection)
    items = defaultdict(list)
    matches = _records(connection, """
        SELECT r.uid statement_uid,r.contract_uid,
               CAST(json_extract(r.confirmed_json,'$.gross_cents') AS INTEGER) statement_cents,
               CAST(json_extract(d.value,'$.actual.gross_cents') AS INTEGER) item_cents,
               c.student_id,c.uid case_uid,e.*
          FROM revenue_vic_rcti r
          JOIN revenue_vic_rcti_student rs ON rs.rcti_uid=r.uid AND rs.simulation=0
          JOIN revenue_enrolment_components e ON e.uid=rs.component_uid
          JOIN revenue_commercial_cases c ON c.id=e.commercial_case_id
          JOIN json_each(r.confirmed_json,'$.comparison.lines') d
            ON json_extract(d.value,'$.expected.component_uid')=rs.component_uid
           AND json_extract(d.value,'$.actual.period')=rs.period
         WHERE r.details_confirmed=1 AND r.simulation=0
    """)
    for row in matches:
        if row["item_cents"] and row["statement_cents"]:
            items[row["statement_uid"]].append(row)

    receipts = defaultdict(list)
    for row in _records(connection, """
        SELECT b.uid,b.rcti_uid,b.received_on,b.cents
          FROM revenue_vic_rcti_bank b
         WHERE b.simulation=0 ORDER BY b.received_on,b.confirmed_at,b.uid
    """):
        if row["rcti_uid"] in items:
            receipts[row["rcti_uid"]].append(row)

    result = []
    for statement_id, payments in receipts.items():
        statement = items[statement_id]
        within_scope = [row for row in statement if str(row["student_id"]) in students]
        if not within_scope:
            continue
        due = statement[0]["statement_cents"]
        full_assignment = sum(row["item_cents"] for row in statement) == due
        received = min(due, sum(payment["cents"] for payment in payments))
        dates = {payment["received_on"] for payment in payments}
        per_student = defaultdict(list)
        school_identities = set()
        for row in statement:
            school, stage, identity = _component_school_and_stage(connection, model, tables, row)
            school_identities.add(identity)
            per_student[(row["student_id"], school)].append({**row, "school": school, "stage": stage})
        full_for_day = full_assignment and received == due and len(dates) == 1
        single_assignment = full_assignment and len(per_student) == 1
        if full_assignment and not (full_for_day or single_assignment) and len(within_scope) == len(statement):
            # A shared canonical school identifies the whole statement.
            # Multiple partial payments still cannot be split by student.
            school = ""
            if len(school_identities) == 1 and None not in school_identities:
                _, school = next(iter(school_identities))
            line = {**statement[0], "student_id": "", "school": school, "stage": ()}
            for day, source, amount in _applied_rcti_payments(payments, due):
                entry = _rcti_entry(line, statement_id, day, source, amount)
                entry["issue"] = ("RCTI 总到账已确认，学生分配待核实" if school else
                                  "RCTI 总到账已确认，学生及学校分配待核实")
                result.append(entry)
            continue
        for (student_id, _), sources in per_student.items():
            if str(student_id) not in students:
                continue
            line = sources[0]
            if full_for_day:
                allocations = [(next(iter(dates)), str(student_id), sum(item["item_cents"] for item in sources))]
            elif single_assignment:
                allocations = _applied_rcti_payments(payments, due)
            else:
                allocations = [(day, f"{student_id}:{day}", None) for day in sorted(dates)]
            for day, source, amount in allocations:
                entry = _rcti_entry(line, statement_id, day, source, amount)
                if amount is None:
                    entry.update(status="待核实", issue="RCTI 到账未明确分配到单个学生与到账日")
                result.append(entry)
    return result


def _institution_candidates(connection, students, today, pilot, actor_id, direct_rows):
    from revenue import vic_rcti
    from revenue.institution_commission_draft import CONFIRMED, InstitutionCommissionDraft

    reserved = {row["component_period"] for row in direct_rows}
    repository = RevenueRepository(connection)
    catalogue = {}
    for source in _records(connection, """
        SELECT s.uid FROM revenue_rule_snapshots s
         WHERE s.rule_kind='commission' AND json_extract(s.canonical_json,'$.pilot_entity_id')=0
           AND json_extract(s.canonical_json,'$.pilot_simulation')=?
           AND EXISTS(SELECT 1 FROM revenue_audit_events e WHERE e.aggregate_uid=s.uid AND e.action=?)
    """, (pilot.simulation, CONFIRMED)):
        try:
            workflow = InstitutionCommissionDraft(repository, pilot, source["uid"], actor_id)
        except (LookupError, PermissionError):
            continue
        terms = workflow.terms()
        if not terms or terms.get("payment_mode") == vic_rcti.PAYMENT:
            continue
        for candidate in workflow.candidates(terms):
            student_id = str(candidate["student_id"])
            if student_id not in students or candidate.get("reason") or not candidate.get("gross_cents"):
                continue
            key = (candidate["component_uid"], candidate["academic_period"])
            if key in reserved:
                continue
            candidate["school_name"] = candidate.get("school_name") or workflow.name
            catalogue.setdefault(key, []).append((workflow, candidate))

    result = []
    for key, eligible in catalogue.items():
        workflow, candidate = eligible[0]
        school = candidate["school_name"]
        row = {
            "metric": "commission_available", "student_id": str(candidate["student_id"]),
            "date": today, "source_id": f"{key[0]}:{key[1]}",
            "school": school, "school_key": _school_key(school),
            "stage": ("higher",) if workflow.target[0] == "provider" else (),
            "currency": "AUD", "amount_cents": candidate["gross_cents"],
            "net_cents": candidate["net_cents"], "gst_cents": candidate["gst_cents"],
            "label": "已核对的机构佣金", "status": "可申领", "issue": "",
            "href": f"/revenue/institution-commission-drafts/{quote(workflow.uid, safe='')}",
        }
        if len(eligible) > 1:
            row.update(amount_cents=None, issue="同一入学计佣期有多份可用条款", status="待核实")
        result.append(row)
    return result


def load_finance_metrics(connection, students, guardian_rows, today, *,
                         school_pilot=None, actor_id=None, metric=None, metrics=None):
    """Load only the selected read model, with current eligibility on demand."""
    if not students:
        return []
    tables = {row[0] for row in connection.execute(
        "SELECT name FROM sqlite_master WHERE type IN ('table','view')"
    )}
    available_metrics = {"guardian_fees", "commission_claimed", "commission_received", "commission_available"}
    if metrics is None:
        metrics = available_metrics if metric is None else {metric}
    rows = []
    if "guardian_fees" in metrics and {
        "revenue_fee_items", "revenue_commercial_cases", "revenue_rule_snapshots",
    } <= tables:
        rows.extend(_guardian_fees(connection, students, guardian_rows, tables))
    if not metrics - {"guardian_fees"} or "revenue_commission_lines" not in tables:
        return rows

    lines = _commission_context(connection, tables, students)
    if "commission_claimed" in metrics:
        rows.extend(_issued_claims(connection, lines))
    if "commission_available" in metrics and (day := business_date_iso(today)):
        available = _available_commission(connection, lines, day)
        rows.extend(available)
        if school_pilot and actor_id is not None:
            rows.extend(_institution_candidates(connection, students, day, school_pilot, actor_id, available))
    if "commission_received" in metrics:
        rows.extend(_allocated_receipts(connection, lines))
        if {"revenue_vic_rcti", "revenue_vic_rcti_student", "revenue_vic_rcti_bank"} <= tables:
            rows.extend(_rcti_receipts(connection, tables, students))
    invoice_metrics = metrics & {"commission_claimed", "commission_received"}
    if invoice_metrics:
        invoice_metric = next(iter(invoice_metrics)) if len(invoice_metrics) == 1 else None
        rows.extend(_formal_school_invoice_metrics(connection, tables, students, invoice_metric))
    return rows
