"""Existing CRM reminder-center views for student planning."""

from calendar import monthrange
from datetime import date
from html import escape
import json
from urllib.parse import quote, urlencode

from student_planning import (
    FOLLOWUP_STATUSES, KINDS, assignment, grade_label, scheduled_date,
)


PATH = "/reminders/student-planning"
REMINDER_FILTERS = {
    "future": "未到提醒日期", "due": "待提醒", "overdue": "已逾期",
    "paused": "暂缓", "done": "已完成", "dismissed": "已忽略",
}
VISA_PERIODS = {"year": "一年内", "half": "六个月内", "quarter": "三个月内", "expired": "已逾期"}


def esc(value):
    return escape(str(value if value is not None else ""), quote=True)


def href(**params):
    return f"{PATH}?{urlencode(params)}" if params else PATH


def _date(value):
    return value.strftime("%d/%m/%Y") if value else "待补资料"


def _options(options, selected, empty=""):
    default = f'<option value="">{esc(empty)}</option>' if empty else ""
    return default + "".join(
        f'<option value="{esc(key)}"{" selected" if str(key) == str(selected) else ""}>{esc(label)}</option>'
        for key, label in options.items()
    )


def _fields(**values):
    return "".join(f'<input type="hidden" name="{key}" value="{esc(value)}">' for key, value in values.items())


def _months_after(today, months):
    year, month = divmod(today.year * 12 + today.month - 1 + months, 12)
    return date(year, month + 1, min(today.day, monthrange(year, month + 1)[1]))


def _filter_period(target, today, period):
    if period == "expired":
        return target < today
    limits = {"year": _months_after(today, 12), "half": _months_after(today, 6),
              "quarter": _months_after(today, 3)}
    return period not in limits or today <= target <= limits[period]


def _reminder_status(today, target, remind_on, status, reminder):
    if status in {"completed", "deferred"}:
        return "done" if status == "completed" else "paused"
    if reminder in {"Completed", "Dismissed", "Cancelled"}:
        return {"Completed":"done", "Dismissed":"dismissed", "Cancelled":"paused"}[reminder]
    if today > target:
        return "overdue"
    return "due" if remind_on <= today else "future"


def _for_kind(student, kind, include_visa):
    return student["plans"].get(kind) if kind != "visa" or include_visa else None


def _missing(student, include_visa):
    return [label for label in student["missing"] if include_visa or label != "学生签证到期日"]


def _followup_form(student, plan, followup, users, csrf):
    sid = student["student_id"]
    status = _options(FOLLOWUP_STATUSES, followup.get("status") or "pending")
    owners = _options(users, followup.get("owner_id"), "学生负责员工（默认）")
    custom_date = followup.get("reminder_date") if followup.get("target_date") == plan.target.isoformat() else ""
    fields = _fields(csrf=csrf, student_id=sid, kind=plan.kind, action="followup",
                     revision=followup.get("revision", 0), target_date=plan.target.isoformat(), plan_key=plan.key)
    return f"""<details><summary>登记跟进</summary>
      <form class="stack-form" method="post" action="{PATH}">{fields}
        <label>跟进状态<select name="status">{status}</select></label>
        <label>负责员工<select name="owner_id">{owners}</select></label>
        <label>自定提醒日期<input type="date" name="reminder_date" value="{esc(custom_date)}">
          <small>留空使用系统提醒日期。</small></label>
        <label>跟进备注<textarea name="notes" maxlength="2000" rows="2">{esc(followup.get("notes"))}</textarea></label>
        <button class="secondary compact">保存跟进</button>
      </form></details>"""


def _profile_form(student, csrf):
    fields = _fields(csrf=csrf, student_id=student["student_id"], kind="students", action="profile")
    years = esc(student["grade_year"])
    grades = _options({i: grade_label(i) for i in range(13)}, student["grade_level"], "选择登记年级")
    end = esc(student["bachelor_end_date"])
    return f"""<form class="stack-form" method="post" action="{PATH}">{fields}
      <label>登记年份<input type="number" name="grade_year" min="1900" value="{years}"></label>
      <label>登记年级<select name="grade_level">{grades}</select></label>
      <label>本科预计毕业日期<input type="date" name="bachelor_end_date" value="{end}"></label>
      <button class="secondary compact">保存已核实资料</button>
    </form>"""


def _history(connection, student_id, include_visa):
    items = []
    for event in connection.execute(
        """SELECT h.*,u.display_name FROM student_planning_history h LEFT JOIN users u ON u.id=h.actor_id
            WHERE h.student_id=? ORDER BY h.id DESC""",
        (student_id,),
    ):
        key = event["plan_key"].split("-", 1)[0]
        if key == "visa" and not include_visa:
            continue
        payload = json.loads(event["event_json"])
        if key == "profile":
            year, grade, end = payload["after"]
            details = " · ".join(filter(None, (f"{year} {grade_label(grade)}" if year else "", end)))
            summary = f"更新登记资料 {details}".strip()
        elif "schedule_changed" in payload:
            summary = (f"{KINDS.get(key, key)} · 计划日期更新为 {payload['schedule_changed']}"
                       f" · 提醒日期 {payload['reminder_date']}")
        else:
            label = FOLLOWUP_STATUSES.get(payload["status"], payload["status"])
            summary = f"{KINDS.get(key, key)} · {payload['target_date']} · {label} {payload['notes']}".strip()
        items.append(f'<li><strong>{esc(event["occurred_at"][:16].replace("T", " "))}</strong> '
                     f'{esc(event["display_name"] or "系统")} · {esc(summary)}</li>')
    return '<ul>' + "".join(items) + '</ul>' if items else '<p>暂无跟进历史。</p>'


def render(connection, students, followups, users, default_owner, today, query, csrf, *,
           can_edit=False, can_edit_profile=False, include_visa=False):
    allowed_kinds = {key: value for key, value in KINDS.items() if key != "visa" or include_visa}
    kind = query.get("kind", "year7")
    if kind not in {*allowed_kinds, "students", "missing"}:
        kind = "year7"
    selected = query.get("student", "")
    counts = {key: sum(key in student["plans"] for student in students.values()) for key in allowed_kinds}
    counts.update(students=len(students), missing=sum(bool(_missing(s, include_visa)) for s in students.values()))
    labels = {**allowed_kinds, "students": "学生资料", "missing": "资料待补"}
    tabs = "".join(
        f'<a class="{"active" if kind == key else ""}" href="{esc(href(kind=key))}">'
        f'{esc(label)} <span>{counts[key]}</span></a>' for key, label in labels.items()
    )
    top = f"""<section class="panel"><div class="panel-head"><h2>升学与签证统计</h2>
       <a class="secondary button-link" href="/reminders">返回提醒中心</a></div>
       <nav class="reminder-tabs" aria-label="统计类别">{tabs}</nav></section>"""
    student = students.get(selected)
    if selected and not student:
        return top + '<section class="panel"><p>学生档案不存在。</p></section>'

    if kind in {"students", "missing"} and student:
        grade = student["current_grade"] or "待补资料或已超出中小学年级"
        school = student["school"] or "待补资料"
        year = student["grade_anchor_year"]
        value = f'{year} {grade_label(student["grade_anchor_level"])}' if year else "待补资料"
        form = _profile_form(student, csrf) if can_edit_profile else ""
        name = " ".join(filter(None, (student["passport_first_name"], student["passport_last_name"])))
        return top + f"""<section class="panel"><h3>{esc(name)} · {esc(selected)}</h3>
          <p>学校 {esc(school)} · 登记年级 {esc(value)} · 当前年级 {esc(grade)}</p>
          {form}<h3>跟进历史</h3>{_history(connection, selected, include_visa)}</section>"""

    reminder_states = {
        (row["student_id"], row["source_event_id"]): row["status"]
        for row in connection.execute(
            "SELECT student_id,source_event_id,status FROM reminders WHERE source_module='student_planning'"
        )
    }
    entries = []
    for sid, student in students.items():
        if selected and sid != selected:
            continue
        name = " ".join(filter(None, (student["passport_first_name"], student["passport_last_name"])))
        student_link = f'<a href="/students/{quote(sid, safe="")}">{esc(name or sid)}</a>'
        data_link = f'<a href="{esc(href(kind="students", student=sid))}">资料和历史</a>'
        course = student["course"]
        if not course:
            course = "当前课程待核对" if kind == "visa" else student["bachelor_course"]
        school = " · ".join(filter(None, (student["school"], course))) or "待补资料"
        if kind in {"students", "missing"}:
            missing = _missing(student, include_visa)
            if kind == "missing" and not missing:
                continue
            entries.append((date.min, f'<tr><td>{student_link}</td><td>{esc(school)}</td>'
                            f'<td>{esc(student["current_grade"] or "—")}</td>'
                            f'<td>{esc("、".join(missing) or "—")}</td><td>{data_link}</td></tr>'))
            continue
        plan = _for_kind(student, kind, include_visa)
        if not plan:
            continue
        followup = followups.get((sid, plan.key), {})
        remind_on = scheduled_date(plan, followup)
        status = followup.get("status") or "pending"
        reminder_status = _reminder_status(
            today, plan.target, remind_on, status, reminder_states.get((sid, plan.key)),
        )
        if query.get("status") and query["status"] != status:
            continue
        if query.get("reminder") and query["reminder"] != reminder_status:
            continue
        visa_cells = ""
        if kind == "visa":
            if query.get("year") and str(plan.target.year) != query["year"]:
                continue
            if query.get("month") and str(plan.target.month) != query["month"]:
                continue
            if not _filter_period(plan.target, today, query.get("period")):
                continue
            visa_cells = f'<td>{esc(plan.visa_type)}</td><td>{(plan.target - today).days}</td>'
        _, owner = assignment(student, followup, users, default_owner)
        form = _followup_form(student, plan, followup, users, csrf) if can_edit else ""
        target = str(plan.target.year) if kind in {"year7", "foundation", "bachelor"} else _date(plan.target)
        entries.append((plan.target, f"""<tr><td>{student_link}<br>{data_link}</td>
            <td>{esc(school)}<br>{esc(student["current_grade"] or "")}</td>{visa_cells}
            <td>{esc(target)}<br><small>{esc(plan.source)}</small></td>
            <td>{_date(remind_on)}<br>{REMINDER_FILTERS[reminder_status]}</td><td>{esc(owner or "未分配")}</td>
            <td>{FOLLOWUP_STATUSES[status]}<br>{esc(followup.get("notes"))}{form}</td></tr>"""))

    filters = ""
    if kind in allowed_kinds:
        visa_filters = ""
        if kind == "visa":
            years = sorted({student["plans"]["visa"].target.year for student in students.values()
                            if "visa" in student["plans"]})
            visa_filters = f"""<label>到期年份<select name="year">{_options({year:year for year in years}, query.get("year"), "全部年份")}</select></label>
                <label>到期月份<select name="month">{_options({i:i for i in range(1,13)}, query.get("month"), "全部月份")}</select></label>
                <label>到期范围<select name="period">{_options(VISA_PERIODS, query.get("period"), "全部日期")}</select></label>"""
        filters = f"""<form method="get" class="row-actions" action="{PATH}">{_fields(kind=kind, student=selected)}
          {visa_filters}<label>提醒状态<select name="reminder">{_options(REMINDER_FILTERS,query.get("reminder"),"全部提醒")}</select></label>
          <label>跟进状态<select name="status">{_options(FOLLOWUP_STATUSES,query.get("status"),"全部状态")}</select></label>
          <button class="secondary compact">查询</button></form>"""
    headings = ("学生", "学校及课程", "当前年级", "待补资料", "资料") if kind in {"students", "missing"} else (
        "学生", "学校及课程", *(("签证类别", "剩余天数") if kind == "visa" else ()),
        "签证到期日" if kind == "visa" else ("本科预计毕业" if kind == "master" else "申请学年"),
        "提醒日期", "负责员工", "跟进状态及备注",
    )
    header = "".join(f'<th scope="col">{label}</th>' for label in headings)
    rows = "".join(row for _, row in sorted(entries, key=lambda item: item[0]))
    rows = rows or f'<tr><td colspan="{len(headings)}">暂无符合条件的学生。</td></tr>'
    history = f'<h3>跟进历史</h3>{_history(connection, selected, include_visa)}' if selected else ""
    return top + f"""<section class="panel"><div class="panel-head"><h3>{labels[kind]} · {len(entries)} 名学生</h3></div>
       {filters}<div class="table-wrap"><table><thead><tr>{header}</tr></thead><tbody>{rows}</tbody></table></div>
       {history}</section>"""
