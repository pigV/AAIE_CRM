"""Read-only school commission reporting over the existing settlement evidence."""

from collections import defaultdict
from dataclasses import dataclass
from urllib.parse import quote, urlencode

from dashboard_business_time import business_date_iso
from revenue.commission_receivables import scope
from revenue.kokos_intake import href as agent_href
from revenue.master_agent_receivables import receivable_scope, recorded_receivables
from revenue import school_commission_settlement as cash
from revenue.school_commission_history import ROOT as HISTORY, SchoolCommissionHistory, latest_reviews

URL = "/revenue/reconciliation"
AMOUNTS = ("receivable", "claimed", "billed", "received", "unpaid")
LABELS = ("应收", "已申领", "已开票／已确认 RCTI", "已到账净额", "未收")
GROUPS = {"month": "按月", "quarter": "按季度", "year": "按年"}


@dataclass(frozen=True)
class Filters:
    start: str
    end: str
    school: str
    payer: str
    student: str
    year: str
    phase: str
    group: str
    page: int

    @classmethod
    def parse(cls, query, today):
        def field(key, default=""):
            return (query.get(key) or [default])[0].strip() or default

        start, end = field("start", today[:4] + "-01-01"), field("end", today)
        if business_date_iso(start) != start or business_date_iso(end) != end or not start <= end <= today:
            raise ValueError("请输入有效日期，开始日期须早于或等于截止日，截止日须为今天或之前。")
        school, payer, student = (field(key) for key in ("school", "payer", "student"))
        year, phase, group, page = field("year"), field("phase"), field("group", "month"), field("page", "1")
        if any(len(v) > 120 for v in (school, payer, student)) or len(year) not in (0, 4) or (year and not year.isascii()):
            raise ValueError("筛选条件无效。")
        if ((year and not year.isdecimal()) or len(phase)>48 or group not in GROUPS
                or len(page)>6 or not page.isascii() or not page.isdecimal() or int(page)<1):
            raise ValueError("筛选条件无效。")
        return cls(start,end,school,payer,student,year,phase,group,int(page))

    def href(self, **overrides):
        values = {**vars(self), **overrides}
        return URL+"?"+urlencode({"school_report":"1", **{k:v for k,v in values.items() if v}})

    def matches(self, row):
        for field in ("year","phase"):
            if getattr(self,field) and getattr(self,field)!=str(row.get(field) or ""):
                return False
        if self.school and self.school.casefold()!=row["school"].casefold():
            return False
        if self.payer and self.payer.casefold()!=row["payer"].casefold():
            return False
        return not self.student or self.student.casefold() in f'{row["student_id"]} {row["student"]}'.casefold()


def valid_day(value):
    # Missing evidence must remain distinguishable from a zero amount.
    return business_date_iso(value) or ""


def period_fields(facts):
    if facts.get("component_uid") and facts.get("student_id"):
        period = scope(facts)
        return period.year, period.phase or facts.get("academic_period")
    return facts.get("commission_year"), facts.get("instalment_no") or facts.get("academic_period")


def group_key(day, group):
    if not day:
        return "日期待核对"
    if group=="year":
        return day[:4]
    if group=="quarter":
        return f'{day[:4]} Q{(int(day[5:7])-1)//3+1}'
    return day[:7]


def totals(rows):
    return {field:sum((row[field] or 0) for row in rows) for field in AMOUNTS}


class SchoolCommissionReport:
    def __init__(self, reconciliation, filters):
        self.model, self.filters = reconciliation, filters
        self.db = reconciliation.db
        self.schools = dict(self.db.execute("SELECT id,school_name FROM schools"))
        self.students = {}

    def _student(self, student_id, fallback):
        if not student_id:
            return fallback
        if student_id not in self.students:
            row=self.db.execute("""SELECT passport_first_name,passport_last_name
                                   FROM students WHERE student_id=?""",(student_id,)).fetchone()
            self.students[student_id]=" ".join(part for part in row if part) if row else ""
        return self.students[student_id] or fallback or student_id

    def _identity(self, facts, row):
        student_id = facts.get("student_id") or ""
        year, phase = period_fields(facts)
        school = self.schools.get(facts.get("school_id")) or facts.get("school_name") or facts.get("school") or ""
        if facts.get("component_uid") and (not school or not year and phase in {"first_year","year_1"}):
            linked_school, commenced = self._component_school_and_date(facts["component_uid"])
            school = school or linked_school
            if not year and commenced and phase in {"first_year","year_1"}:
                year=int(commenced[:4])
        return {"student_id":student_id,"student":self._student(student_id,facts.get("student_name") or row.get("student","")),
                "school":school,"payer":row.get("party",""),"year":year,"phase":phase}

    def _component_school_and_date(self, component):
        row=self.db.execute("""SELECT coalesce(a.school_id,s.school_id),
               (SELECT min(f.actual_commencement_date) FROM revenue_commencement_facts f
                 WHERE f.enrolment_component_id=e.id AND f.status='confirmed'
                 HAVING count(DISTINCT f.actual_commencement_date)=1)
            FROM revenue_enrolment_components e LEFT JOIN cycle_final_acceptances a ON a.id=e.final_acceptance_id
                 LEFT JOIN student_school_enrolments s ON s.id=e.school_enrolment_id WHERE e.uid=?""",(component,)).fetchone()
        return (self.schools.get(row[0],""),valid_day(row[1])) if row else ("","")

    def _row(self, source, facts, **fields):
        return {**dict.fromkeys(AMOUNTS),**self._identity(facts,source),
                "status":source["stage"],"reference":source["reference"],"source":source["source"],
                "origin":"","claim_date":"","invoice_date":"","last_paid":"","kind":source["kind"],
                "note":"","pending_amount":None,"course":facts.get("course") or facts.get("course_name") or "",
                "channel":{"vic":"维州 RCTI","invoice":"正式发票","claim":"正式申领",
                           "history":"历史凭证","bank":"待匹配银行款","forecast":"ACT 核价"}.get(source["kind"],"待申领"),
                **fields}

    def _project(self, row):
        kind=row["kind"]
        facts=row.get("report_facts") or {}
        end=self.filters.end
        source_day=valid_day(row["date"])
        claim_day=valid_day(row.get("claim_date"))
        qualifying=valid_day(facts.get("claimable_on") or facts.get("eligible_on"))
        if kind=="bank":
            return None
        if kind=="pending":
            return self._row(row,facts,origin=source_day,note=row["reason"])
        initial=row.get("initial")
        if kind=="forecast":
            if not initial:
                return None
            return self._initial(row,facts,initial,qualifying or source_day)
        if kind=="candidate":
            origin=qualifying or source_day
            if not origin:
                return self._row(row,facts,note="缺可核实的应收日期",pending_amount=row["expected"])
            return self._row(row,facts,origin=origin,receivable=row["expected"])
        if kind=="claim":
            return self._row(row,facts,origin=claim_day,claim_date=claim_day,
                             receivable=row["claimed"],claimed=row["claimed"])
        if kind=="invoice":
            origin=qualifying or claim_day or source_day
            if source_day>end:
                if row.get("report_kind")=="act" and initial:
                    return self._initial(row,facts,initial,qualifying)
                if claim_day and claim_day<=end:
                    return self._row(row,facts,origin=origin,claim_date=claim_day,
                                     receivable=row["claimed"],claimed=row["claimed"],status="已申领待开票")
                if qualifying and qualifying<=end and row.get("report_kind")!="act":
                    return self._row(row,facts,origin=qualifying,receivable=row["expected"],status="已符合申领条件")
                return None
            if changes := row.get("invoice_adjustments"):
                from revenue.school_invoice_corrections import line_deltas

                visible_changes = [change for change in changes if change["day"] <= end]
                effective = row["original_billed"] + sum(line_deltas(visible_changes)[row["invoice_line_uid"]])
                row = {**row,"billed":effective,"correction":"已留档学校佣金发票更正" if visible_changes else ""}
            if row.get("claim_via_invoice"):
                claim_day=source_day
            claimed=(row["billed"] if row.get("claim_via_invoice") else row["claimed"]) if claim_day and claim_day<=end else None
            return self._settled(row,facts,source_day,origin,claimed,claim_day)
        if kind=="vic":
            recorded=valid_day(row.get("confirmed_at"))
            if recorded>end:
                return None
            detail=valid_day(row.get("detail_confirmed_at"))
            if not facts or detail>end:
                gross=row.get("statement_gross",row["billed"]) if recorded else None
                return self._row(row,{},origin=source_day,status="RCTI 待分配到学生期次",
                                 invoice_date=source_day if gross is not None else "",
                                 receivable=gross,billed=gross,note="公司汇总，学生期次待核对")
            return self._settled(row,facts,source_day,source_day,None,"")
        return None

    def _initial(self, row, facts, initial, fallback_day):
        day=valid_day(initial.get("issue_date")) or fallback_day
        if day>self.filters.end:
            return None
        return self._row({**row,"kind":"forecast","stage":"ACT 初始核价","reference":initial.get("number",row["reference"])},
                         facts,origin=day,pending_amount=row["expected"],note="初始核价参考金额")

    def _settled(self, row, facts, invoice_day, origin, claimed, claim_day):
        if not invoice_day or row["billed"] is None:
            return self._row(row,facts,origin=origin,note="单据金额或日期待核对",pending_amount=row["billed"])
        payments=[p for p in row["payments"] if (day:=valid_day(p["received_date"])) and day<=self.filters.end]
        received=sum(p["invoice_cents"] for p in payments)
        legacy=any((day:=valid_day(p["received_on"])) and day<=self.filters.end for p in row.get("legacy_bank",[]))
        return self._row(row,facts,origin=origin,claim_date=claim_day,invoice_date=invoice_day,
                         last_paid=max((valid_day(p["received_date"]) for p in payments), default=""),
                         receivable=row["billed"],claimed=claimed,billed=row["billed"],received=received,
                         unpaid=None if legacy else max(0,row["billed"]-received),
                         status="旧流水待分配" if legacy else "多收待处理" if received>row["billed"] else
                         "已冲回" if row["billed"]==0 else "已收齐" if received==row["billed"] else
                         "部分到账" if received>0 else "待到账",note=row.get("correction") or "")

    def _unallocated(self, sources):
        links={row["key"]:row["source"] for row in sources if row["kind"]=="bank" and row["source"]}
        end=self.filters.end
        returned=defaultdict(int)
        for event in self.model._events(cash.RETURN):
            if (day:=valid_day(event["day"])) and day<=end:
                returned[event["receipt_uid"]]+=event["unallocated"]
        for event in self.model._events(cash.BANK):
            day=valid_day(event["day"])
            if not day or day>end:
                continue
            current=self.db.execute("""SELECT p.amount_cents,p.allocated_cents,e.legal_name
                FROM revenue_payments p LEFT JOIN revenue_entities e ON e.id=p.revenue_entity_id
                WHERE p.uid=? AND p.status='confirmed' AND p.counterparty_kind='institution'
                AND p.payment_direction='received'""",(event["uid"],)).fetchone()
            if not current:
                continue
            value=current[0]-current[1]-returned[event["uid"]]
            if value<=0:
                continue
            kind, target=event["scope"].split(":",1)
            href=links.get("bank:"+event["uid"],"")
            if kind=="vic":
                href=cash.ROOT+"?"+urlencode({"kind":"vic","target":target,"evidence":event["document_uid"]})
            elif href:
                href+="&"+urlencode({"evidence":event["document_uid"]})
            source={"kind":"bank","stage":"银行款待匹配","reference":event["reference"],
                    "party":current[2] or "维州教育局","source":href}
            yield self._row(source,{},origin=day,pending_amount=value,note="待分配余额")

    def _historical(self):
        model=SchoolCommissionHistory(self.model.repo,self.model.actor,self.model.sim)
        reviews=defaultdict(list)
        for row in latest_reviews(self.db,self.model.sim,as_of=self.filters.end):
            reviews[row["batch_uid"]].append(row)
        for batch in model.batches(as_of=self.filters.end):
            source={"kind":"history","stage":"历史待核对","reference":batch["number"],"party":batch["payer"],
                    "source":HISTORY+"?batch="+quote(batch["uid"],safe="")}
            day=valid_day(batch["issued_on"])
            entries=reviews[batch["uid"]]
            for row in entries:
                yield self._row(source,{**batch,**row,"school_name":batch.get("school")},
                                origin=day,pending_amount=row["gross_cents"],status="历史凭证 · "+{
                                    "paid":"已核实到账","claimed":"已核实申领","unclaimed":"已核实未申领",
                                    "pending":"待核对",
                                }[row["state"]],note="历史凭证金额单列")
            unresolved=batch["gross_cents"]-sum(row["gross_cents"] for row in entries if row["state"]!="unclaimed")
            if unresolved>0 or not entries:
                yield self._row(source,{**batch,"school_name":batch.get("school")},origin=day,
                                pending_amount=max(0,unresolved),note="公司汇总，学生或凭证待核对")

    def _master_agent_rows(self, direct_rows):
        def exact_scope(row):
            year, phase = str(row.get("year") or ""), str(row.get("phase") or "")
            if row["student_id"] and row["school"] and row["course"] and year.isdecimal() and phase.isdecimal():
                return receivable_scope(row["student_id"], row["school"], row["course"], year, phase)
            return None

        direct = defaultdict(list)
        for row in direct_rows:
            if row["receivable"] is not None and row["origin"] and row["origin"] <= self.filters.end:
                if key := exact_scope(row):
                    direct[key].append(row)

        scopes, offer_periods = set(), set()
        for item, payer in recorded_receivables(self.db):
            day = valid_day(item["recorded_at"])
            if not day or day > self.filters.end or item["currency"] != "AUD":
                continue
            key = receivable_scope(item["student_id"], item["institution"], item["course"],
                                   item["year"], item["phase"])
            offer_period = (item["offer_id"], item["year"], item["phase"])
            if key in scopes or offer_period in offer_periods:
                continue
            scopes.add(key)
            offer_periods.add(offer_period)

            matches = direct.get(key, ())
            formal_overlap = any(row["kind"] in {"claim","invoice","vic"} for row in matches)
            for row in matches:
                if row["kind"] == "candidate":
                    row.update(receivable=None, status="同一期已有代理应收", note="应收计入代理明细。")
            cents = item["receivable_cents"]
            source = {"kind":"master_agent","party":payer,"stage":"已登记代理应收",
                      "reference":f'Offer #{item["offer_id"]} · {item["uid"]}',
                      "source":agent_href(agent=item["agent_uid"], section="receivables") + "#master-agent-receivables"}
            facts = {"student_id":item["student_id"],"school":item["institution"],"course":item["course"],
                     "commission_year":item["year"],"instalment_no":item["phase"]}
            yield self._row(source,facts,origin=day,channel=f"Master Agent · {payer}",
                            status="同一期重复待核对" if formal_overlap else source["stage"],
                            note=(item["course"] + (" · 同期已有正式院校记录，应收暂计在院校行。" if formal_overlap else "")),
                            receivable=None if formal_overlap else cents,
                            pending_amount=cents if formal_overlap else None)

    def data(self):
        raw=self.model.rows()
        parameters=self.filters
        records=[]
        seen_rcti=set()
        seen=set()
        for source in raw:
            if source.get("key") and source["key"] in seen:
                continue
            if source.get("key"):
                seen.add(source["key"])
            row=self._project(source)
            if row is None:
                continue
            if row["status"]=="RCTI 待分配到学生期次":
                if row["source"] in seen_rcti:
                    continue
                seen_rcti.add(row["source"])
            records.append(row)
        records.extend(self._unallocated(raw))
        seen_legacy=set()
        for rcti in (row for row in raw if row["kind"]=="vic"):
            for credit in rcti.get("legacy_bank",[]):
                uid=credit["uid"]
                if uid in seen_legacy:
                    continue
                seen_legacy.add(uid)
                records.append(self._row({**rcti,"kind":"bank","stage":"RCTI 旧流水待分配"}, {},
                                         origin=valid_day(credit["received_on"]),pending_amount=credit["cents"],
                                         note="已登记公司到账，学生期次待核对"))
        records.extend(self._historical())
        agent_rows = list(self._master_agent_rows(records))
        records.extend(agent_rows)
        rows=[row for row in records if parameters.matches(row) and (
              not row["origin"] or parameters.start<=row["origin"]<=parameters.end)]
        rows.sort(key=lambda row:(row["origin"],row["school"],row["student_id"],row["reference"]))
        groups=defaultdict(list)
        for row in rows:
            groups[group_key(row["origin"],parameters.group)].append(row)
        return {"rows":rows,"total":totals(rows),
                "rcti_total":totals([row for row in rows if row["kind"]=="vic"]),
                "groups":[(period,totals(items)) for period,items in sorted(groups.items())],
                "schools":sorted({row["school"] for row in records if row["school"]}),
                "payers":sorted({row["payer"] for row in records if row["payer"]}),
                "phases":sorted({str(row["phase"]) for row in records if row["phase"]})}
