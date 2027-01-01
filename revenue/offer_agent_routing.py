"""Record the actual submission channel on each Offer, separately from commission."""

from datetime import date
from html import escape
import json
import re

from revenue.kokos_intake import ENTITY
from revenue.master_agent_contracts import agent_directory, claim_basis, iso_date
from revenue.repository import new_uid
from revenue.state_school_commission import authority_contracts, school_commission_assignment

ACTION = "offer_submission_channel_reviewed"
PENDING = "pending"
DIRECT = "direct"


def cycle_stream(db, student_id, selected=None):
    rows = db.execute(
        """SELECT id,education_stream FROM application_cycles WHERE student_id=? AND
           ((? IS NOT NULL AND id=?) OR (? IS NULL AND status='active'))""",
        (student_id, selected, selected, selected),
    ).fetchall()
    if len(rows)==1:
        return rows[0][1]
    return ""


def suggest(db, student_id, *, cycle=None, school_id=None, year_level="", simulation=False, today=None):
    if cycle_stream(db, student_id, cycle) == "higher_education":
        return ENTITY, "高教初始预选 KOKOS，请按实际递交修改和确认。"
    if re.fullmatch(r"(?:year\s*|y\s*)?12(?:\s*年级)?",str(year_level or "").strip(),re.I):
        return PENDING, "Year 12 不是新的直接申请默认场景。"
    if not school_id:
        return PENDING, "请先核对院校和实际递交渠道。"
    sector,state = school_commission_assignment(db).get(int(school_id),("", ""))
    if sector == "public":
        stamp = (today or date.today()).isoformat()
        confirmed = [json.loads(payload) for _,payload in authority_contracts(db,state,simulation) if payload]
        if not any(row.get("start","") and row["start"] <= stamp <= (row.get("end") or "9999-12-31")
                   for row in confirmed):
            return PENDING, "这所公校暂无可核实的直签合同，请按实际递交手动选择代理。"
    if sector not in {"public","private"}:
        return PENDING, "请先核对院校和实际递交渠道。"
    return DIRECT, "学校 Offer 预选 AAIE 直接递交，请按实际递交确认。"


def records_for_student(db, student_id):
    rows = db.execute(
        """SELECT a.after_json FROM revenue_audit_events a JOIN offers o ON CAST(o.id AS TEXT)=a.aggregate_uid
              WHERE a.action=? AND o.student_id=? ORDER BY a.id DESC""", (ACTION,student_id),
    )
    data = {}
    for raw, in rows:
        row = json.loads(raw)
        data.setdefault(row["offer_id"],row)
    return data


def save(db, offer_id, student_id, form, actor, occurred_at, *, suffix=""):
    key = "submission_agent" + suffix
    if key not in form:
        return None
    selected = form.get(key)
    if not isinstance(selected,str) or not selected or len(selected)>100:
        raise ValueError("请选择有效的 Offer 递交渠道。")
    verified = form.get("submission_confirmed"+suffix) == "1"
    officer = str(form.get("submission_office"+suffix) or "")
    course = str(form.get("submission_course"+suffix) or "").strip()
    indicated = str(form.get("submission_date"+suffix) or "").strip()
    note = str(form.get("submission_evidence"+suffix) or "").strip()
    if len(course)>200 or len(note)>600 or officer not in {"","melbourne","guangzhou"}:
        raise ValueError("请核对课程段、递交办公室及凭证说明。")
    offer = db.execute("SELECT id,school_name,application_cycle_id FROM offers WHERE id=? AND student_id=?",
                       (offer_id,student_id)).fetchone()
    if offer is None:
        raise ValueError("Offer 不属于当前学生。")
    if selected in {PENDING,DIRECT}:
        agent = None
    else:
        agent = db.execute("SELECT legal_name FROM revenue_entities WHERE uid=? AND entity_type='master_agent'",
                           (selected,)).fetchone()
        if agent is None and selected!=ENTITY:
            raise ValueError("该 Master Agent 不存在，请重新选择。")
        if agent is None and verified:
            raise ValueError("KOKOS 尚未登记，只能先保存候选。")
    if selected!=ENTITY:
        officer = ""
    if indicated:
        indicated = iso_date(indicated,"实际递交日期")
        if indicated > date.today().isoformat():
            raise ValueError("实际递交日期不能晚于今天。")
    if verified and (selected==PENDING or not course or not indicated or not note or not offer["application_cycle_id"]):
        raise ValueError("确认实际递交渠道前，请先关联申请周期，并填写课程段、递交日期和凭证依据。")
    if verified and selected == ENTITY and officer != "melbourne":
        if officer != "guangzhou" or not claim_basis(db,ENTITY,indicated,offer["school_name"],course,officer):
            raise ValueError("Guangzhou 或办公室未确认的 KOKOS Offer 须先确认合同覆盖。")
    current = records_for_student(db,student_id).get(int(offer_id))
    revision = str(form.get("submission_revision"+suffix) or "")
    values = {"offer_id":int(offer_id),"cycle_id":offer["application_cycle_id"],"institution":offer["school_name"],
              "course":course,"channel":selected,"office":officer,"submitted_on":indicated,"evidence":note,
              "verified":verified}
    if current and all(current.get(k)==v for k,v in values.items()):
        return current
    if (current or {}).get("uid","") != revision:
        raise ValueError("此 Offer 的递交归属已变更，请刷新后再核对。")
    if verified and current and current["verified"] and current["evidence"] == note:
        raise ValueError("已核对的递交信息有更改，请填写本次更正的凭证依据。")
    record = {**values,"uid":new_uid("offer-channel")}
    db.execute("""INSERT INTO revenue_audit_events(uid,action,aggregate_type,aggregate_uid,before_json,
                   after_json,actor_user_id,occurred_at) VALUES(?,?,'offer_submission_channel',?,?,?,?,?)""",
               (record["uid"],ACTION,str(offer_id),json.dumps(current,ensure_ascii=False) if current else None,
                json.dumps(record,ensure_ascii=False),actor,occurred_at))
    if verified and selected not in {DIRECT, PENDING}:
        from revenue.master_agent_receivables import MasterAgentReceivables
        from revenue.repository import RevenueRepository
        from staging_environment import ACTIVE

        MasterAgentReceivables(RevenueRepository(db), actor,
                              simulation=getattr(ACTIVE, "mode", None) != "production").recheck(offer_id=offer_id)
    return record


def agency_routes(db, student_id, cycle_id):
    return [record for record in records_for_student(db, student_id).values()
            if record["cycle_id"] == cycle_id and record["verified"] and record["channel"] not in {PENDING,DIRECT}]


def agent_student_search(db, agents, agent_uid, search):
    """Report the latest saved Offer attribution without inferring a channel."""
    directory = {item["uid"]: item["legal_name"] for item in agents}
    directory.setdefault(ENTITY, "KOKOS")
    if agent_uid and agent_uid not in directory:
        raise ValueError("请选择有效的 Master Agent。")

    keyword = " ".join(search.casefold().split())
    rows = db.execute(
        """WITH latest AS (
               SELECT max(id) AS id FROM revenue_audit_events
               WHERE action=? AND aggregate_type='offer_submission_channel'
               GROUP BY aggregate_uid
           )
           SELECT a.after_json, o.id, o.school_name, o.application_cycle_id,
                  s.student_id, s.passport_first_name, s.passport_last_name, s.english_nickname
           FROM latest l JOIN revenue_audit_events a ON a.id=l.id
           JOIN offers o ON o.id=CAST(a.aggregate_uid AS INTEGER) AND a.aggregate_uid=CAST(o.id AS TEXT)
           JOIN students s ON s.student_id=o.student_id
           WHERE COALESCE(s.deleted_at,'')=''
           ORDER BY s.passport_last_name COLLATE NOCASE, s.passport_first_name COLLATE NOCASE,
                    s.student_id, o.id""", (ACTION,),
    )
    groups = {uid: {"uid": uid, "name": name, "students": set(), "confirmed": set(),
                    "pending": set(), "offers": []} for uid,name in directory.items()
              if not agent_uid or uid == agent_uid}
    for raw, offer_id, institution, cycle_id, student, first, last, nickname in rows:
        record = json.loads(raw)
        group = groups.get(record.get("channel"))
        if group is None:
            continue
        name = " ".join(part for part in (first, last) if part)
        reverse = " ".join(part for part in (last, first) if part)
        preferred = " ".join(part for part in (nickname, last) if part)
        if keyword and not any(keyword in " ".join(value.casefold().split())
                               for value in (student, name, reverse, preferred)):
            continue
        confirmed = (record.get("verified") is True and record.get("institution") == institution
                     and record.get("cycle_id") == cycle_id)
        group["students"].add(student)
        group["confirmed" if confirmed else "pending"].add(student)
        group["offers"].append(dict(student=student, name=name, institution=institution,
             course=record.get("course"), offer_id=offer_id, date=record.get("submitted_on"), confirmed=confirmed))
    return {"agents": directory, "agent": agent_uid, "search": search, "groups": [
        {**group, **{key:len(group[key]) for key in ("students","confirmed","pending")}}
        for group in groups.values()
    ]}


def offer_claim_basis(db, offer_id, student_id, matching_date, *, agent_uid=""):
    record = records_for_student(db,student_id).get(int(offer_id))
    if not record or not record["verified"] or record["channel"] in {DIRECT,PENDING}:
        return None
    if agent_uid and record["channel"] != agent_uid:
        return None
    current = db.execute("SELECT school_name,application_cycle_id,offer_status FROM offers WHERE id=? AND student_id=?",
                         (offer_id,student_id)).fetchone()
    if not current or (current["school_name"],current["application_cycle_id"]) != (
        record["institution"],record["cycle_id"]
    ) or str(current["offer_status"] or "").lower() in {
        "void","voided","cancelled","canceled","expired","rejected","superseded","withdrawn","invalid_record"
    }:
        return None
    return claim_basis(db,record["channel"],matching_date,record["institution"],record["course"],record["office"])


def channel_select(agents, selected=PENDING, *, suffix="", automatic_label=""):
    values = {PENDING:"递交渠道待核对",DIRECT:"AAIE 直接递交",ENTITY:"KOKOS"}
    values.update({item["uid"]:item["legal_name"] for item in agents if item["uid"]!=ENTITY})
    if automatic_label:
        values = {"": automatic_label, **values}
    if not isinstance(selected, str) or selected not in values:
        selected = PENDING
    options = "".join(f'<option value="{escape(key, quote=True)}"{" selected" if key==selected else ""}>{escape(label)}</option>'
                      for key,label in values.items())
    return (f'<label class="offer-channel-select">递交渠道'
            f'<select name="submission_agent{escape(suffix, quote=True)}">{options}</select></label>')


def fields(agents, selected=PENDING, hint="", *, suffix="", record=None):
    record = record or {}
    def attr(value):
        return escape(str(value or ""),quote=True)
    office = record.get("office","")
    offices = "".join(f'<option value="{value}"{" selected" if value==office else ""}>{label}</option>'
                      for value,label in (("","待核对／不适用"),("melbourne","Melbourne"),("guangzhou","Guangzhou")))
    msg = attr(hint) if not record else "实际渠道已核对" if record["verified"] else "已保存候选，待核对"
    return (
        f'<fieldset class="offer-submission-channel"><legend>递交渠道／Master Agent</legend>'
        + channel_select(agents, record.get("channel", selected), suffix=suffix)
        + f'<small>{msg}</small><details{" open" if record and record["verified"] else ""}><summary>实际递交核对</summary>'
        f'<label>KOKOS 办公室<select name="submission_office{suffix}">{offices}</select></label>'
        f'<label>课程段<input name="submission_course{suffix}" value="{attr(record.get("course"))}" maxlength="200"></label>'
        f'<label>实际递交日期<input type="date" name="submission_date{suffix}" value="{attr(record.get("submitted_on"))}"></label>'
        f'<label>凭证依据<input name="submission_evidence{suffix}" value="{attr(record.get("evidence"))}" maxlength="600"></label>'
        f'<input type="hidden" name="submission_revision{suffix}" value="{attr(record.get("uid"))}">'
        f'<label><input type="checkbox" name="submission_confirmed{suffix}" value="1"'
        f'{" checked" if record.get("verified") else ""}> 已核对这份 Offer 的实际递交渠道</label>'
        '</details></fieldset>'
    )
