"""Read-only school commission forecasts, separate from formal revenue."""

from calendar import monthrange
from collections import Counter
from datetime import date, timedelta
from html import escape
from urllib.parse import quote, urlencode

from dashboard_business_time import business_date_iso
from revenue.commission_receivables import scope
from revenue.school_commencement import school_courses_for_confirmation
from revenue.school_commission_history import confirmed_reservations
from revenue.school_commission_ownership import TRANSFER_MESSAGE, school_commission_claim_block
from revenue.school_commission_report import period_fields
from revenue.state_school_commission import school_commission_assignment
from student_category import LOCAL_COMMISSION_MESSAGE

TITLE = "学校佣金收入预测"
URL = "/revenue/reconciliation?school_forecast=1"
HORIZONS = (3, 6, 12)


def _month(day, offset):
    year, month = divmod(day.year * 12 + day.month - 1 + offset, 12)
    return date(year, month + 1, min(day.day, monthrange(year, month + 1)[1]))


def forecast_window(today, months):
    if months not in HORIZONS:
        raise ValueError("请选择未来 3、6 或 12 个月。")
    return today + timedelta(days=1), _month(today, months)


def _day(value):
    value = business_date_iso(value)
    return date.fromisoformat(value) if value else None


def _scope(facts):
    return scope(facts) if facts.get("student_id") and facts.get("component_uid") else None


def _overlaps(period, periods):
    return any(period.overlaps(other) for other in periods) if period else False


def _entry(row, facts, status, reason, *, day=None, cents=None, channel="pending", date_source=""):
    year, phase = period_fields(facts)
    return {
        "school": facts.get("school_name") or "",
        "student": row.get("student") or facts.get("student_id") or "",
        "student_id": facts.get("student_id") or "",
        "school_id": facts.get("school_id"),
        "party": row.get("party") or "",
        "period": " · ".join(str(value) for value in (year, phase) if value) or row.get("period") or "",
        "reference": row.get("reference") or "",
        "source": row.get("source") or "",
        "status": status,
        "reason": reason,
        "day": day,
        "date_source": date_source,
        "cents": cents,
        "channel": channel,
    }


def forecast_records(rows, *, start, end, reservations, excluded_schools=()):
    """Convert reviewed source rows to mutually identified forecast channels."""
    formal = []
    for row in rows:
        facts = row.get("report_facts") or {}
        valid_candidate = row["kind"] == "candidate" and row.get("expected") is not None and _day(
            facts.get("claimable_on") or facts.get("eligible_on") or row.get("date")
        )
        if row["kind"] in {"claim", "invoice", "vic"} or valid_candidate:
            if period := _scope(facts):
                formal.append(period)

    future_claims = []
    for row in rows:
        kind = row["kind"]
        facts = row.get("report_facts") or {}
        if str(row.get("report_kind") or "").lower() == "nsw" or facts.get("school_id") in excluded_schools:
            continue
        if kind == "invoice":
            balance, due = row.get("balance"), _day(row.get("due"))
            if row.get("payments"):
                received = sum(payment["invoice_cents"] for payment in row["payments"]
                               if (day := _day(payment["received_date"])) and day < start)
                balance = row["billed"] - received
            if not balance or balance <= 0:
                continue
            if row.get("correction") or "correction" in row.get("flags", ()):
                yield _entry(row, facts, "待核对发票差额", "先核对原发票与对账记录。", cents=balance)
            elif not due:
                yield _entry(row, facts, "到账日待核对", "缺已确认的付款到期日或收件凭证。", cents=balance)
            elif due < start:
                state = "截至日到期" if due == start - timedelta(days=1) else "已逾期"
                yield _entry(row, facts, state, "保留原到期日，待取得新的付款日期。", day=due,
                             cents=balance, date_source="原到期日")
            elif due <= end:
                yield _entry(row, facts, "已有正式应收", "按正式发票到期日列出待到账余额，实际到账以银行凭证为准。",
                             day=due, cents=balance, channel="cash", date_source="正式发票到期日")
            continue
        if kind == "vic":
            billed, balance = row.get("billed"), row.get("balance")
            if billed is not None and (balance is None or balance > 0):
                yield _entry(row, facts, "维州 RCTI 待核对", "须有可核实的付款日期及学生分配，季度规则本身不确定到账日。",
                             cents=balance)
            continue
        if kind in {"claim", "candidate"}:
            if kind == "candidate" and not _day(facts.get("claimable_on") or facts.get("eligible_on") or row.get("date")):
                yield _entry(row, facts, "计佣日期待核对", "须有可核实的应收日期。", cents=row.get("expected"))
            else:
                yield _entry(row, facts, "已有应收，到账日待核对",
                             "已在正式报表或申领流程内，待确认开票和付款日期。",
                             cents=row.get("claimed") or row.get("expected"))
            continue
        if kind == "forecast":
            yield _entry(row, facts, "ACT 核价待核对", "待教育局核价、最终发票及收件凭证。",
                         cents=row.get("expected"))
            continue
        if kind != "pending":
            continue
        period = _scope(facts)
        if _overlaps(period, formal) or (period and _overlaps(period, reservations(period.student))):
            continue
        terms = row.get("forecast_terms") or {}
        if terms.get("target") == ("authority", "ACT"):
            yield _entry(row, facts, "ACT 核价待核对", "初始核价仅供参考，须等教育局确认及最终发票。")
            continue
        amount = facts.get("projected_cents")
        day = _day(facts.get("claimable_on"))
        ready = (facts.get("receivable_status") == "未到申领日" and type(amount) is int and amount > 0
                 and day and facts.get("tuition_review") and facts.get("evidence") and period)
        if ready:
            if not start <= day <= end:
                continue
            term_start, term_end = _day(terms.get("start")), _day(terms.get("end"))
            if not term_start or not term_end or not term_start <= day <= term_end:
                yield _entry(row, facts, "合同覆盖待核对", "申领日期未获有效合同覆盖，须核对续约或适用版本。",
                             cents=amount)
            elif not terms.get("payer_verified"):
                yield _entry(row, facts, "付款主体待核对", "须核对付款主体和已签合同。", cents=amount)
            else:
                future_claims.append((period, day, amount, row, facts))
            continue
        yield _entry(row, facts, "计佣凭证待核对", row.get("reason") or "开学、计佣学费或申领日期待核对。")

    handled = set()
    for index, (period, day, amount, row, facts) in enumerate(future_claims):
        if index in handled:
            continue
        matches = {i for i, other in enumerate(future_claims) if period.overlaps(other[0])}
        handled.update(matches)
        if len(matches) > 1:
            yield _entry(row, facts, "计佣期次待核对", "同一学生期次有多条可排期记录，请先核实适用合同。")
        else:
            yield _entry(row, facts, "有据可排期", "已核对适用合同、计佣学费和学生期次。到账日待正式付款依据。",
                         day=day, cents=amount, channel="claim", date_source="合同最早申领日")


class SchoolCommissionForecast:
    def __init__(self, reconciliation, today, months):
        self.model = reconciliation
        self.start, self.end = forecast_window(today, months)
        self.months = months

    def _intake_leads(self, existing, assignments):
        db = self.model.db
        tracked = {(item["student_id"], item["school_id"]) for item in existing}
        for case_id, case_uid in db.execute("SELECT id,uid FROM revenue_commercial_cases WHERE status='open'"):
            for course in school_courses_for_confirmation(db, case_id, tolerate_unavailable_coe=True):
                student = course["student_id"]
                school = course["school_id"]
                identity = student, school
                if identity in tracked or assignments.get(school) == ("public", "NSW"):
                    continue
                coe_day = _day(course.get("coe_date"))
                day = coe_day or _day(course.get("expected_date"))
                if course.get("actual_commencement_date") or (
                    day and not self.start <= day <= self.end
                ) or (not day and not course.get("coe_unavailable")):
                    continue
                block = school_commission_claim_block(db, course["application_cycle_id"], student)
                if block in {TRANSFER_MESSAGE, LOCAL_COMMISSION_MESSAGE}:
                    continue
                tracked.add(identity)
                reason = block or "须确认实际开学、适用合同和计佣学费。"
                if course.get("coe_id") and not coe_day:
                    reason = ("CoE 原件未能核实，当前仅有 Offer 日期。" if day else "CoE 原件及开学日期待核实。") + reason
                basis = "CoE 课程开始日" if coe_day else "Offer 预计开学日" if day else "日期待核对"
                yield _entry({"source": "/revenue/cases/" + quote(case_uid, safe="")},
                             course, "开学线索待核对", reason, day=day, date_source=basis)

    def data(self):
        db = self.model.db
        assignments = school_commission_assignment(db)
        nsw = {school for school, assignment in assignments.items() if assignment == ("public", "NSW")}
        cache = {}
        def reservations(student):
            if student not in cache:
                cache[student] = confirmed_reservations(db, student, self.model.sim)
            return cache[student]
        records = list(forecast_records(self.model.rows(), start=self.start, end=self.end,
                                        reservations=reservations, excluded_schools=nsw))
        records.extend(self._intake_leads(records, assignments))
        schools = dict(db.execute("SELECT id,school_name FROM schools"))
        for row in records:
            row["school"] = schools.get(row["school_id"]) or row["school"]
        return forecast_summary(records, self.start, self.end)


def forecast_summary(rows, start, end):
    months = {}
    month = start.replace(day=1)
    while month <= end:
        months[month.strftime("%Y-%m")] = Counter()
        month = _month(month, 1)
    for row in rows:
        if row["channel"] != "pending":
            months[row["day"].strftime("%Y-%m")][row["channel"]] += row["cents"]
    return {"rows": rows, "months": months,
            "claim": sum(amounts["claim"] for amounts in months.values()),
            "cash": sum(amounts["cash"] for amounts in months.values())}


def render(today, months, data):
    def text(value):
        return escape(str(value) if value is not None else "—", quote=True)

    def aud(cents):
        return f"{cents / 100:,.2f}" if cents is not None else "—"

    def table(headings, rows):
        return ('<div class="table-wrap"><table><thead><tr>'
                + "".join(f'<th scope="col">{heading}</th>' for heading in headings)
                + "</tr></thead><tbody>"
                + "".join("<tr>" + "".join(f"<td>{cell}</td>" for cell in row) + "</tr>" for row in rows)
                + "</tbody></table></div>")

    start, end = forecast_window(today, months)
    choices = " · ".join(f'<a href="{text(URL + "&" + urlencode({"months": value}))}"'
                         + (' aria-current="page"' if value == months else "")
                         + f'>未来 {value} 个月</a>' for value in HORIZONS)
    summary = [(month, aud(amounts["claim"]), aud(amounts["cash"])) for month, amounts in data["months"].items()]
    summary.append(("合计", aud(data["claim"]), aud(data["cash"])))
    result = [
        f'<section class="revenue-panel"><h2>{TITLE}</h2><nav aria-label="预测期间">{choices}</nav>',
        f'<p>{start} 至 {end} · 澳元</p>',
        '<p>预计申领按已核对的合同日期排期。预计到账为已在正式报表中的未收余额，'
        '按正式到期日展示。两列分别用于安排申领和跟进收款。'
        '凭证不足及逾期金额在明细列示。</p>',
        '<p><a href="/revenue/reconciliation?school_report=1">查看正式佣金报表</a></p>',
        table(("月份", "预计申领", "预计到账（已在正式应收）"), summary),
    ]
    for channel, title in (("claim", "预计申领明细"), ("cash", "预计到账明细"), ("pending", "待核对及逾期")):
        rows = []
        for row in data["rows"]:
            if row["channel"] != channel:
                continue
            source = f'<a href="{text(row["source"])}">查看来源</a>' if row["source"] else "—"
            rows.append((text(row["school"] or row["party"]), text(row["student"]), text(row["period"]),
                         text(row["day"]), text(row["date_source"]), aud(row["cents"]),
                         text(row["status"]), text(row["reason"]), source))
        result.extend((f"<h3>{title}</h3>", table(("学校或付款方", "学生", "计佣期次", "日期", "日期依据",
                                                 "金额（AUD）", "状态", "说明", "来源"), rows)
                       if rows else "<p>当前期间暂无记录。</p>"))
    return "".join([*result, "</section>"])
