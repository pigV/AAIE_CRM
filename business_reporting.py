"""Fixed CRM reports, evaluated from a single read-only database snapshot."""

from calendar import monthrange
from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import date
import json
import re

from dashboard_business_time import business_date_iso


REPORTS = {
    "overview": ("综合总览", "按所选区间查看经营指标。"),
    "signed": ("签约人数", "按首次进档日期统计。"),
    "coe": ("CoE 学生", "按已核实的 CoE 签发日期统计。"),
    "grant": ("学生签证下签", "按实际下签日期统计。"),
    "refusal": ("学生签证拒签", "按实际拒签决定日期统计。"),
    "university": ("大学录取", "按学生接受 Offer 的日期统计。"),
    "guardian": ("590 下签", "按实际下签日期统计监护人案件。"),
    "guardian_fees": ("590 对应服务费", "按选定下签案件汇总关联的服务费。"),
    "commission_received": ("佣金实收", "按已确认到账日期统计。"),
    "commission_claimed": ("佣金已申领", "按正式申领日期统计。"),
    "commission_available": ("当前可 CLAIM", "按查询当天的申领资格和未申领余额计算。"),
    "trend": ("年度趋势", "查看月度走势，或按同一月份比较两年。"),
}

REPORT_MODULES = {
    "overview": (),
    "signed": (),
    "coe": ("coe_oshc",),
    "grant": ("visa",),
    "refusal": ("visa",),
    "university": ("higher_education",),
    "guardian": ("visa",),
    "guardian_fees": ("visa", "revenue_commission"),
    "commission_received": ("revenue_commission",),
    "commission_claimed": ("revenue_commission",),
    "commission_available": ("revenue_commission",),
    "trend": (),
}

MONEY = frozenset({"guardian_fees", "commission_received", "commission_claimed", "commission_available"})
BUSINESS_METRICS = tuple(metric for metric in REPORTS if metric not in {"overview", "trend"})
PERIOD_METRICS = tuple(metric for metric in BUSINESS_METRICS if metric != "commission_available")
SCHOOL_FILTERS = frozenset(BUSINESS_METRICS) - {"signed", "guardian", "guardian_fees"}
STAGE_FILTERS = frozenset({"signed", "coe", "grant", "refusal", "university"})
_COMPOSITE_REPORTS = {"overview", "trend"}
AS_OF_METRICS = frozenset({"guardian", "guardian_fees"})
_SCHOOL_STAGES = frozenset({"primary", "secondary"})
_HIGHER_STAGES = frozenset({"foundation", "diploma", "bachelor", "postgraduate"})
STAGES = {
    "school": "小学及中学",
    "primary": "小学",
    "secondary": "中学（含高中）",
    "higher": "高等教育",
    "foundation": "预科",
    "diploma": "文凭课程",
    "bachelor": "本科",
    "postgraduate": "研究生",
}
_MONTH = re.compile(r"\d{4}-\d{2}")
_DAY = re.compile(r"\d{4}-\d{2}-\d{2}")
_DATE_MESSAGE = "日期需使用 YYYY-MM 或 YYYY-MM-DD 格式，起始日期应早于或等于结束日期。"
_MAX_SAVED = 12


def normalize_school(value):
    return " ".join(str(value or "").split()).casefold()


def _parameter(params, key, default=""):
    value = params.get(key, default)
    if isinstance(value, (tuple, list)):
        value = value[0] if value else default
    return str(value or "").strip()


def _parse_date(value, *, end=False):
    if _MONTH.fullmatch(value):
        first = date.fromisoformat(value + "-01")
        return first.replace(day=monthrange(first.year, first.month)[1]) if end else first
    if _DAY.fullmatch(value):
        return date.fromisoformat(value)
    raise ValueError(_DATE_MESSAGE)


@dataclass(frozen=True)
class ReportFilters:
    metric: str
    start: date
    end: date
    school: str
    stage: str
    as_of: bool
    year1: int
    year2: int
    cutoff: int
    view: str
    page: int
    chart_metric: str = ""
    trend_mode: str = "yoy"
    currency: str = ""
    chart_style: str = "bar"

    @classmethod
    def parse(cls, params, today, *, default_metric="signed"):
        metric = _parameter(params, "metric") or default_metric
        if metric not in REPORTS:
            raise ValueError("报表类型无效。")
        end_value = _parameter(params, "end") or today.isoformat()
        try:
            end = _parse_date(end_value, end=True)
            start_value = _parameter(params, "start") or date(end.year, 1, 1).isoformat()
            start = _parse_date(start_value)
        except ValueError:
            raise ValueError(_DATE_MESSAGE) from None
        school = normalize_school(_parameter(params, "school")) if metric in SCHOOL_FILTERS | _COMPOSITE_REPORTS else ""
        if len(school) > 300:
            raise ValueError("学校名称过长。")
        stage = _parameter(params, "stage") if metric in STAGE_FILTERS | _COMPOSITE_REPORTS else ""
        if stage and stage not in STAGES:
            raise ValueError("学段无效。")
        try:
            year1 = int(_parameter(params, "year1") or today.year - 1)
            year2 = int(_parameter(params, "year2") or today.year)
            cutoff = int(_parameter(params, "cutoff") or "12")
            page_number = int(_parameter(params, "page") or "1")
        except ValueError:
            raise ValueError("年份、截止月份或页码无效。") from None
        if not (1 <= year1 <= 9999 and 1 <= year2 <= 9999 and 1 <= cutoff <= 12 and page_number >= 1):
            raise ValueError("年份、截止月份或页码无效。")
        view = _parameter(params, "view") or "summary"
        if view not in {"summary", "records", "pending"}:
            raise ValueError("报表明细类型无效。")
        chart_metric = _parameter(params, "chart_metric") if metric == "trend" else ""
        if chart_metric and chart_metric not in PERIOD_METRICS:
            raise ValueError("趋势指标无效。")
        trend_mode = (_parameter(params, "trend_mode") or "yoy") if metric == "trend" else "yoy"
        if trend_mode not in {"yoy", "monthly", "range"}:
            raise ValueError("趋势比较方式无效。")
        chart_style = (_parameter(params, "chart_style") or "bar"
                       if metric == "trend" and trend_mode == "yoy" else "bar")
        if chart_style not in {"bar", "line"}:
            raise ValueError("图表样式无效。")
        range_chart = metric == "trend" and trend_mode == "range"
        as_of_metric = chart_metric if range_chart else metric
        as_of = as_of_metric in AS_OF_METRICS and _parameter(params, "as_of") == "1"
        if start > end and not as_of and metric not in {"trend", "commission_available"}:
            raise ValueError(_DATE_MESSAGE)
        if range_chart and not as_of:
            months = (end.year - start.year) * 12 + end.month - start.month + 1
            if start > end:
                raise ValueError(_DATE_MESSAGE)
            if months > 120:
                raise ValueError("按区间生成月度图时，请选择不超过 120 个月。")
        currency = _parameter(params, "currency").upper() if metric in MONEY or chart_metric in MONEY else ""
        if currency and not re.fullmatch(r"[A-Z]{3}", currency):
            raise ValueError("币种无效。")
        return cls(metric, start, end, school, stage, as_of, year1, year2, cutoff, view, page_number,
                   chart_metric, trend_mode, currency, chart_style)

    def parameters(self):
        values = {"metric": self.metric, "school": self.school, "stage": self.stage, "currency": self.currency}
        if self.metric == "trend":
            values.update(year1=self.year1, year2=self.year2, cutoff=self.cutoff,
                          chart_metric=self.chart_metric, trend_mode=self.trend_mode)
            if self.trend_mode == "yoy":
                values["chart_style"] = self.chart_style
            if self.trend_mode == "range":
                values["end"] = self.end.isoformat()
                if self.as_of:
                    values["as_of"] = "1"
                else:
                    values["start"] = self.start.isoformat()
        elif self.metric != "commission_available":
            values["end"] = self.end.isoformat()
            if self.as_of:
                values["as_of"] = "1"
            else:
                values["start"] = self.start.isoformat()
        return {key: value for key, value in values.items() if value}


def row_stages(row):
    values = row.get("stages") or row.get("stage") or ()
    return {values} if isinstance(values, str) else set(values)


def _stage_matches(stages, stage):
    if stage == "school":
        return "school" in stages or bool(stages & _SCHOOL_STAGES)
    if stage == "higher":
        return "higher" in stages or bool(stages & _HIGHER_STAGES)
    return stage in stages


def report_rows(rows, filters):
    """Return counted records and relevant data gaps, before aggregation."""
    counted, pending = [], []
    start, end = filters.start.isoformat(), filters.end.isoformat()
    for row in rows:
        if row["metric"] != filters.metric:
            continue
        if filters.metric not in SCHOOL_FILTERS:
            school = ""
        else:
            school = normalize_school(row.get("school_key") or row.get("school"))
        if filters.school and school and school != filters.school:
            continue
        currency = str(row.get("currency") or "").upper()
        if filters.currency and currency and currency != filters.currency:
            continue
        stages = row_stages(row)
        stage_unknown = bool(filters.stage) and (
            not stages
            or (filters.stage in _SCHOOL_STAGES and "school" in stages and not stages & _SCHOOL_STAGES)
            or (filters.stage in _HIGHER_STAGES and "higher" in stages and not stages & _HIGHER_STAGES)
        )
        if filters.stage and not stage_unknown and not _stage_matches(stages, filters.stage):
            continue
        day = business_date_iso(row.get("date"))
        current = filters.metric == "commission_available"
        if day and not current and (day > end or (not filters.as_of and day < start)):
            continue
        unknown = (
            (not current and not day)
            or (filters.school and not school)
            or stage_unknown
            or (filters.metric in MONEY and (row.get("amount_cents") is None or not currency))
        )
        if unknown or row.get("issue") or row.get("countable") is False:
            pending.append(row)
        if not unknown and row.get("countable") is not False:
            counted.append(row)
    return counted, pending


def summarize(rows, metric):
    if metric not in MONEY:
        key = "source_id" if metric == "guardian" else "student_id"
        return len({row[key] for row in rows if row.get(key)})
    totals, seen = {}, set()
    for row in rows:
        currency = str(row.get("currency") or "").upper()
        source = row.get("source_id")
        amount = row.get("amount_cents")
        if not currency or not source or amount is None or (currency, source) in seen:
            continue
        seen.add((currency, source))
        totals[currency] = totals.get(currency, 0) + amount
    return totals


def filters_for_metric(filters, metric, **changes):
    """Keep only the parent report's filters that apply to this metric."""
    return replace(filters, metric=metric,
                   school=filters.school if metric in SCHOOL_FILTERS else "",
                   stage=filters.stage if metric in STAGE_FILTERS else "",
                   currency=filters.currency if metric in MONEY else "",
                   as_of=filters.as_of and metric in AS_OF_METRICS, **changes)


def trend_metrics(filters, allowed):
    if filters.chart_metric:
        return (filters.chart_metric,) if filters.chart_metric in allowed else ()
    return tuple(metric for metric in ("signed", "grant") if metric in allowed)


def trend_years(filters):
    if filters.trend_mode == "monthly":
        return (filters.year2,)
    return tuple(dict.fromkeys((filters.year1, filters.year2)))


def monthly_trend(rows, filters, metrics=("signed", "grant")):
    results = {}
    for metric in metrics:
        for year in trend_years(filters):
            end_day = monthrange(year, filters.cutoff)[1]
            window = filters_for_metric(filters, metric, start=date(year, 1, 1),
                                        end=date(year, filters.cutoff, end_day))
            counted, pending = report_rows(rows, window)
            month_rows = [[] for _ in range(filters.cutoff)]
            for row in counted:
                month = int(business_date_iso(row["date"])[5:7])
                month_rows[month - 1].append(row)
            results[(metric, year)] = {
                "months": [summarize(month, metric) for month in month_rows],
                "total": summarize(counted, metric),
                "pending": len(pending),
            }
    return results


def monthly_range(rows, filters, metric):
    scoped = filters_for_metric(filters, metric)
    counted, pending = report_rows(rows, scoped)
    by_month = defaultdict(list)
    for row in counted:
        by_month[business_date_iso(row["date"])[:7]].append(row)
    if scoped.as_of:
        # Include the cutoff month even when no verified case or fee falls in it.
        cutoff_month = scoped.end.isoformat()[:7]
        months = []
        for month in sorted(by_month.keys() | {cutoff_month}):
            start = date.fromisoformat(month + "-01")
            last_day = monthrange(start.year, start.month)[1]
            end = min(start.replace(day=last_day), scoped.end)
            months.append((start, end, summarize(by_month[month], metric)))
        return months, summarize(counted, metric), len(pending)
    cursor = scoped.start.replace(day=1)
    months = []
    while cursor <= scoped.end:
        last_day = monthrange(cursor.year, cursor.month)[1]
        end = min(cursor.replace(day=last_day), scoped.end)
        start = max(cursor, scoped.start)
        totals = summarize(by_month[cursor.isoformat()[:7]], metric)
        months.append((start, end, totals))
        if end == scoped.end:
            break
        cursor = (cursor.replace(year=cursor.year + 1, month=1) if cursor.month == 12
                  else cursor.replace(month=cursor.month + 1))
    return months, summarize(counted, metric), len(pending)


def claim_by_school(rows):
    by_school = defaultdict(list)
    names = {}
    for row in rows:
        name = str(row.get("school") or "").strip()
        key = normalize_school(row.get("school_key") or name)
        names.setdefault(key, name)
        by_school[key].append(row)
    return {key: (names[key], summarize(group, "commission_available")) for key, group in by_school.items()}


def report_school_options(connection, *, school_library, coe, higher_education):
    """Read school names only from directories and records the viewer may access."""
    names = {}
    queries = (
        (school_library, """
            SELECT DISTINCT school_name FROM schools WHERE deleted_at IS NULL
        """),
        (higher_education, """
            SELECT DISTINCT provider_name FROM higher_education_providers
            WHERE active_status='Active' AND review_status='Approved'
        """),
        (coe, """
            SELECT DISTINCT COALESCE(NULLIF(TRIM(c.school_name), ''), TRIM(c.coe_provider))
            FROM coe_oshc c JOIN students s ON s.student_id=c.student_id
            WHERE s.deleted_at IS NULL AND UPPER(c.document_kind) IN ('COE', 'COE_CAAW')
        """),
    )
    for permitted, query in queries:
        if permitted:
            for name, in connection.execute(query):
                key = normalize_school(name)
                if key:
                    names.setdefault(key, name.strip())
    return names


def load_report_rows(connection, metrics, today, **finance_options):
    selected = frozenset(metrics)
    students = {
        str(row["student_id"]): dict(row)
        for row in connection.execute("SELECT * FROM students WHERE deleted_at IS NULL")
    }
    rows, visas = [], []
    if selected & {"signed", "coe", "university"}:
        from reporting_student import load_student_metrics

        rows.extend(load_student_metrics(connection, students))
    if selected & {"grant", "refusal", "guardian", "guardian_fees"}:
        from reporting_visa import load_visa_metrics

        visas = load_visa_metrics(connection, students)
        rows.extend(visas)
    if selected & MONEY:
        from reporting_finance import load_finance_metrics

        guardians = [row for row in visas if row["metric"] == "guardian"]
        rows.extend(load_finance_metrics(connection, students, guardians, today, metrics=selected & MONEY,
                                         **finance_options))
    return [row for row in rows if row["metric"] in selected], students


def saved_report_key(user_id):
    return f"business_reporting_saved:{int(user_id)}"


def decode_saved_reports(encoded):
    try:
        value = json.loads(encoded or "[]")
    except (ValueError, TypeError):
        return []
    if not isinstance(value, list):
        return []
    return [item for item in value[:_MAX_SAVED] if isinstance(item, dict)
            and isinstance(item.get("name"), str) and isinstance(item.get("params"), dict)]


def update_saved_reports(saved, name, params=None):
    name = str(name or "").strip()
    if not name or len(name) > 60:
        raise ValueError("查询名称须为 1 至 60 个字符。")
    remaining = [item for item in saved if item["name"] != name]
    if params is None:
        return remaining
    if len(remaining) >= _MAX_SAVED:
        raise ValueError(f"最多保存 {_MAX_SAVED} 个常用查询。")
    return [{"name": name, "params": params}, *remaining]
