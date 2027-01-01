"""Read models and evidence-review history for the school commission control account."""

from collections import defaultdict
from hashlib import sha256
import json
from urllib.parse import quote, urlencode

from revenue import commission_receivables as receivables
from revenue import school_commission_settlement as cash
from revenue.act_invoice import TARGET as ACT
from revenue.institution_commission_draft import InstitutionCommissionDraft, NSW_CLAIMS_ONLY
from revenue.institution_commission_draft_views import ROOT as DRAFT_ROOT
from revenue.invoice_templates import FORMAL_INVOICE_KIND
from revenue.repository import canonical_json, new_uid
from revenue.school_commencement import can_confirm_coe
from revenue.school_contract_pages import confirmed_contracts, confirmed_url
from revenue.school_invoice_mail import ISSUE_ACTIONS
from revenue.school_invoice_views import URL as INVOICE_URL
from revenue.toorak_settlement import _today, settlement_summary
from revenue.vic_rcti import PAYMENT
from revenue.vic_rcti_reconciliation import VicReconciliation

URL = "/revenue/reconciliation"
REVIEW = "school_commission_reconciliation_exception_reviewed"
FILTERS = {
    "all":"全部","claimable":"待申领或开票","overdue":"逾期","receipt":"待核对收件或到期",
    "short":"少付或部分到账","excess":"疑似多付","unmatched":"待匹配","reconcile":"已付清待核销",
    "completed":"已核销","correction":"差额或更正",
}


def href(**params):
    return URL+"?"+urlencode({"school":"1",**params})


def _period(row):
    year = row.get("commission_year")
    phase = row.get("instalment_no")
    text = str(year or row.get("academic_period") or row.get("period") or "待核对")
    return f"{text} · 第 {phase} 期" if phase else text


def _basis(value):
    return sha256(canonical_json(value).encode()).hexdigest()


def classify(due, received, billed, *, today, reconciled=False, correction=False, uses_due_date=True):
    if billed is None:
        return {"claimable"}
    balance = billed-received
    flags = set()
    if balance>0:
        if uses_due_date and not due:
            flags.add("receipt")
        elif uses_due_date and due<today:
            flags.add("overdue")
        if received:
            flags.add("short")
    elif balance==0:
        flags.add("completed" if reconciled else "reconcile")
    else:
        flags.add("excess")
    if correction:
        flags.add("correction")
    return flags


class SchoolCommissionReconciliation:
    def __init__(self, repo, pilot, actor, *, today=None, formal_candidates=None, active_schools=None, include_pending=False):
        self.repo,self.db,self.pilot,self.actor=repo,repo.connection,pilot,actor
        if not pilot or not can_confirm_coe(self.db,actor):
            raise PermissionError("仅指定佣金核对账号可查看学校佣金对账。")
        self.sim=int(pilot.simulation)
        self.today=today or _today()
        self.formal_candidates=formal_candidates
        self.active_schools=active_schools
        self.include_pending=include_pending

    def _events(self, action):
        return [json.loads(row[0]) for row in self.db.execute(
            """SELECT after_json FROM revenue_audit_events WHERE action=?
                AND json_extract(after_json,'$.simulation')=? ORDER BY id""",
            (action,self.sim),
        )]

    def _workflows(self):
        for target, info in self.registry.items():
            for _,_,uid in info["confirmed"]:
                if uid:
                    workflow=InstitutionCommissionDraft(self.repo,self.pilot,uid,self.actor)
                    yield target,workflow,workflow.terms()

    def _issued(self):
        return list(self.db.execute(
            """SELECT i.*,e.legal_name,a.action,a.after_json FROM revenue_invoices i
                 JOIN revenue_entities e ON e.id=i.revenue_entity_id
                 JOIN revenue_documents d ON d.id=i.document_id
                 JOIN revenue_audit_events a ON a.aggregate_uid=i.uid AND a.action IN (?,?,?)
                WHERE i.status='issued' AND i.document_kind='direct_commission_invoice'
                  AND d.document_kind=? AND i.currency_code='AUD'
                  AND json_extract(a.after_json,'$.simulation')=?
                  AND json_extract(a.after_json,'$.document_uid')=d.uid
                  AND (a.action<>? OR json_extract(a.after_json,'$.state') NOT IN ('VIC','NSW'))
                  AND a.id=(SELECT max(b.id) FROM revenue_audit_events b
                             WHERE b.action=a.action AND b.aggregate_uid=i.uid)
                ORDER BY i.issue_date DESC,i.id DESC""",(*ISSUE_ACTIONS,FORMAL_INVOICE_KIND,self.sim,ISSUE_ACTIONS[1]),
        ))

    def _claim_rows(self):
        rows=self.db.execute(
            """SELECT q.uid,q.claim_number,q.claim_date,q.gross_cents,c.student_id,
                      e.legal_name,ec.uid AS component_uid,coalesce(a.school_id,s.school_id) AS school_id,
                      i.instalment_no,ca.claimed_cents,i.uid AS instalment_uid,
                      y.authoritative_facts_json,c.uid AS case_uid
                 FROM revenue_claims q JOIN revenue_entities e ON e.id=q.revenue_entity_id
                 JOIN revenue_claim_allocations ca ON ca.claim_id=q.id
                 JOIN revenue_commission_instalments i ON i.id=ca.commission_instalment_id
                 JOIN revenue_commission_lines l ON l.id=i.commission_line_id
                 JOIN revenue_enrolment_components ec ON ec.id=l.enrolment_component_id
                 JOIN revenue_commercial_cases c ON c.id=l.commercial_case_id
                 LEFT JOIN cycle_final_acceptances a ON a.id=ec.final_acceptance_id
                 LEFT JOIN student_school_enrolments s ON s.id=ec.school_enrolment_id
                 JOIN revenue_claim_eligibility_evaluations y ON y.claim_id=q.id AND y.commission_line_id=l.id
                WHERE q.status='issued' AND y.eligible=1 AND q.claim_kind='direct'
                  AND json_extract(y.authoritative_facts_json,'$.school_commission_formal')=1
                  AND json_extract(y.authoritative_facts_json,'$.school_commission_simulation')=?""",
            (self.sim,),
        )
        return [dict(row) for row in rows]

    @staticmethod
    def _claim_report_facts(claim):
        facts=json.loads(claim["authoritative_facts_json"])
        return {"student_id":claim["student_id"], "school_id":claim["school_id"],
                "component_uid":claim["component_uid"],
                "commission_year":(facts.get("tuition_review") or {}).get("year"),
                "instalment_no":claim["instalment_no"]}

    def _candidate_rows(self, workflows, issued_claims):
        from revenue.school_commission_overview import SchoolCommissionOverview

        overview=SchoolCommissionOverview(self.db,self.pilot,self.actor,can_view_claims=True,
                                          formal_candidates=self.formal_candidates)
        seen=set()
        for target,info in self.registry.items():
            if target[0]!="school" or not info.get("active"):
                continue
            view="all" if self.include_pending else "claimable"
            for student in overview.read(target,info,view=view)["rows"]:
                if self.include_pending and not student["projects"] and student["reasons"]:
                    reasons=[reason for reason in student["reasons"] if reason not in {receivables.DUPLICATE,receivables.TRANSFER}]
                    if reasons:
                        yield self._pending({"student_id":student["id"],"school_id":target[1],
                                             "reason":"；".join(reasons)},info["name"],confirmed_url(target)+"&students=all")
                for row in student["projects"]:
                    key=(target,row["uid"])
                    if key in seen:
                        continue
                    seen.add(key)
                    yield self._ready(row,info["name"],confirmed_url(target)+"&students=claimable")
        for workflow,terms in workflows.values():
            if terms.get("payment_mode") in {PAYMENT,NSW_CLAIMS_ONLY}:
                continue
            source=DRAFT_ROOT+"/"+quote(workflow.uid,safe="")
            forecast_context=None
            for row in workflow.candidates(terms):
                if not row.get("uid"):
                    if self.include_pending and row.get("reason") and row["reason"] not in {
                        receivables.DUPLICATE,receivables.TRANSFER,
                    }:
                        pending=self._pending(row,terms["payer"],source)
                        if row.get("receivable_status") == "未到申领日":
                            if forecast_context is None:
                                from revenue.institution_contract_versions import payer_review_current

                                forecast_context={
                                    "target":workflow.target,"start":terms.get("start"),"end":terms.get("end"),
                                    "payer_verified":not getattr(workflow,"payer_review_required",False)
                                    or payer_review_current(workflow,terms),
                                }
                            pending["forecast_terms"]=forecast_context
                        yield pending
                    continue
                key=(workflow.target,row["uid"])
                if key in seen:
                    continue
                seen.add(key)
                yield self._ready(row,terms["payer"],source,forecast=workflow.target==ACT)
            for draft in workflow.invoice_history():
                if draft.get("withdrawal") or draft.get("issued_invoice_uid"):
                    continue
                if workflow.target==ACT:
                    from revenue.act_invoice import stage_for

                    stage = stage_for(self.db,draft)
                else:
                    stage={}
                label=("待签发最终发票" if stage.get("confirmation") else "ACT 初始核价待确认" if stage.get("initial")
                       else "发票草稿")
                draft_source=source+"?invoice="+quote(draft["uid"],safe="")
                stale=(self.include_pending and workflow.target!=ACT and workflow.draft_needs_repreview(draft, terms))
                for row in draft["lines"]:
                    if stale:
                        yield self._pending({**row,"reason":"草稿的计佣依据已变化，请重新核对。"},
                                            terms["payer"],draft_source)
                    else:
                        yield self._ready(row,terms["payer"],draft_source,forecast=workflow.target==ACT,
                                          label=label,initial=stage.get("initial"))
        for row in self._claim_rows_cached:
            if row["uid"] in issued_claims:
                continue
            facts=json.loads(row["authoritative_facts_json"])
            year=(facts.get("tuition_review") or {}).get("year")
            yield {"key":"claim:"+row["instalment_uid"],"kind":"claim","reference":row["claim_number"],
                   "party":row["legal_name"],"student":row["student_id"],
                   "period":_period({"commission_year":year,"instalment_no":row["instalment_no"]}),
                   "expected":row["claimed_cents"],"claimed":row["claimed_cents"],"billed":None,
                   "received":None,"balance":None,"flags":{"claimable"},"stage":"已申领待开票",
                   "source":"/revenue/cases/"+quote(row["case_uid"],safe="")+"#revenue-case-direct_commission",
                   "date":row["claim_date"],"payments":[],
                   "report_facts":self._claim_report_facts(row),"claim_date":row["claim_date"]}

    @staticmethod
    def _pending(row,party,source):
        key=_basis([source,row["student_id"],row.get("component_uid"),row.get("commission_year"),
                    row.get("instalment_no"),row.get("academic_period"),row["reason"]])
        return {"key":"pending:"+key,"kind":"pending","reference":row.get("component_uid",""),
                "party":party,"student":row.get("student_name") or row["student_id"],"period":_period(row),
                "expected":None,"claimed":None,"billed":None,"received":None,"balance":None,
                "flags":{"correction"},"stage":"待核对计佣条件","source":source,
                "date":row.get("claimable_on",""),"payments":[],"report_facts":row,"reason":row["reason"]}

    @staticmethod
    def _ready(row,party,source,*,forecast=False,label=None,initial=None):
        return {"key":"candidate:"+source+":"+row["uid"],"kind":"forecast" if forecast else "candidate",
                "reference":row.get("component_uid") or row["uid"],"party":party,
                "student":row.get("student_name") or row["student_id"],"period":_period(row),
                "expected":row["gross_cents"],"claimed":None,"billed":None,"received":None,"balance":None,
                "flags":{"claimable"},"stage":label or ("可提交 ACT 核价" if forecast else "可申领"),
                "source":source,"date":row.get("claimable_on",""),"payments":[],
                "report_facts":row,"initial":initial}

    def _invoice_rows(self, workflows, issued_claims):
        claims=defaultdict(list)
        for claim in self._claim_rows_cached:
            claims[claim["uid"]].append(claim)
        differences=defaultdict(list)
        for review in self._events(cash.DIFFERENCE):
            if review["scope"].startswith("invoice:"):
                differences[review["target_uid"]].append(review)
        from revenue.school_invoice_corrections import adjustments, href as revision_href, line_deltas

        for invoice in self._billed:
            changes = adjustments(self.db,invoice["uid"])
            deltas = line_deltas(changes)
            audit=json.loads(invoice["after_json"])
            link=(INVOICE_URL+"?invoice="+quote(invoice["uid"],safe=""))
            contract,draft_uid=audit.get("contract_draft_uid"),audit.get("draft_uid")
            if invoice["action"]==ISSUE_ACTIONS[1]:
                bound=self.db.execute(
                    "SELECT contract_draft_uid,draft_uid FROM revenue_authority_invoices WHERE invoice_id=?",
                    (invoice["id"],),
                ).fetchone()
                if bound:
                    contract,draft_uid=bound
            original={}
            initial=None
            if contract in workflows and draft_uid:
                workflow,terms=workflows[contract]
                if draft:=workflow.invoice(draft_uid):
                    original={line["uid"]:line for line in draft["lines"]}
                    if workflow.target==ACT and "contract_draft_uid" in draft:
                        from revenue.act_invoice import stage_for

                        initial=stage_for(self.db,draft)["initial"]
                    link=DRAFT_ROOT+"/"+quote(contract,safe="")+"?invoice="+quote(draft_uid,safe="")
            lines=list(self.db.execute(
                "SELECT * FROM revenue_invoice_lines WHERE invoice_id=? ORDER BY sort_order,id",(invoice["id"],),
            ))
            settlement=settlement_summary(self.db,invoice["uid"],[line["id"] for line in lines],
                 invoice["gross_cents"],formal=True,due_date=invoice["due_date"])
            allocated=defaultdict(list)
            for payment in settlement["payments"]:
                allocated[payment["invoice_line_id"]].append(payment)
            for line in lines:
                ids=allocated[line["id"]]
                received=sum(p["invoice_cents"] for p in ids)
                snapshot=original.get(line["source_uid"])
                claim_lines=claims[line["source_uid"]] if line["source_kind"]=="claim" else []
                if claim_lines:
                    issued_claims.add(line["source_uid"])
                case=claim_lines[0] if len(claim_lines)==1 else None
                source=link
                if snapshot:
                    period=_period(snapshot)
                    correction=receivables.change_review(workflow,terms,snapshot,line["gross_cents"])
                    expected=snapshot["gross_cents"]
                elif case:
                    f=json.loads(case["authoritative_facts_json"])
                    period=_period({"commission_year":(f.get("tuition_review") or {}).get("year"),
                                    "instalment_no":case["instalment_no"]})
                    correction={}
                    expected=case["claimed_cents"]
                else:
                    period="待核对"
                    correction={"reason":"缺少可关联的签发明细或原申领记录。"}
                    expected=None
                reconciled=bool(settlement["reconciliation"])
                open_diff=differences[invoice["uid"]]
                billed = line["gross_cents"] + sum(deltas[line["uid"]])
                if changes:
                    source = revision_href(invoice["uid"])
                    correction = {"reason":"已留档学校佣金发票更正"}
                    expected = billed
                flags=classify(settlement["due_date"],received,billed,today=self.today,
                               reconciled=reconciled,correction=bool(correction or open_diff))
                yield {"key":"invoice:"+line["uid"],"kind":"invoice","reference":invoice["invoice_number"],
                       "party":invoice["legal_name"],"student":line["description"],"period":period,
                       "expected":expected,"claimed":case["claimed_cents"] if case else None,
                       "billed":billed,"received":received,"balance":billed-received,
                       "original_billed":line["gross_cents"],"invoice_line_uid":line["uid"],
                       "invoice_adjustments":changes,
                       "flags":flags,"stage":"已核销" if reconciled else "已开票","source":source,
                       "cash_link":cash.ROOT+"?"+urlencode({"kind":"invoice","target":invoice["uid"]}),
                       "date":invoice["issue_date"],"due":settlement["due_date"],"payments":ids,
                       "report_facts":snapshot or (self._claim_report_facts(case) if case else {
                           "student_id":line["student_id"],
                       }),"claim_date":case["claim_date"] if case else None,
                       "claim_via_invoice":bool(snapshot and not case),"report_kind":str(audit.get("state") or "").lower(),
                       "initial":initial,
                       "notes":open_diff,"reconciliation":settlement["reconciliation"],
                       "correction":correction.get("reason",""),
                       "contract":contract or (case and json.loads(case["authoritative_facts_json"]).get("contract_uid")),
                       "claim_number":case["claim_number"] if case else "",
                       "selection_basis": (case and json.loads(case["authoritative_facts_json"]).get("tuition_review"))
                           or (snapshot and snapshot.get("tuition_review"))}

    def _vic_rows(self,workflows):
        differences=defaultdict(list)
        for review in self._events(cash.DIFFERENCE):
            if review["scope"].startswith("vic:"):
                differences[review["target_uid"]].append(review)
        for workflow,terms in workflows.values():
            if terms.get("payment_mode")!=PAYMENT:
                continue
            service=VicReconciliation(workflow)
            for record in self.db.execute(
                "SELECT uid FROM revenue_vic_rcti WHERE contract_uid=? AND simulation=? ORDER BY created_at DESC",
                (workflow.uid,self.sim),
            ):
                uid=record[0]
                detail=service.detail(uid)
                header=detail["review"]["header"]
                confirmed=detail["confirmed"]
                original_link=f"/revenue/vic-rcti/{quote(workflow.uid,safe='')}/{quote(uid,safe='')}"
                cash_link=cash.ROOT+"?"+urlencode({"kind":"vic","target":uid})
                basis=service.compare(uid,current=True)
                diff=service.difference(detail,basis)
                state=detail.get("settlement_status","维州 RCTI")
                notes=differences[uid]
                review=diff.get("last")
                if review:
                    notes=[*notes,review]
                amounts=cash.vic_allocations(self.db,uid)
                all_payments=cash.vic_payment_rows(self.db,uid)
                revision=cash.settlement_revision(all_payments)
                reconciliation=next((event for event in reversed(self._events(cash.RECONCILE))
                                     if event["target_kind"]=="vic" and event["target_uid"]==uid
                                     and event["revision"]==revision),None)
                if not detail["details_confirmed"]:
                    yield {"key":"rcti:"+uid,"kind":"vic","reference":header["number"],"party":header["issuer"],
                           "student":"公司汇总","period":"学生期次待核对","expected":basis["expected_total"],
                           "claimed":None,"billed":confirmed["gross_cents"] if confirmed else None,
                           "received":None,"balance":None,"flags":{"unmatched"}|({"correction"} if diff["pending"] else set()),
                           "stage":"待匹配学生明细","source":original_link,"cash_link":cash_link,
                           "date":header["date"],"notes":notes,"payments":all_payments,
                           "confirmed_at":confirmed.get("confirmed_at") if confirmed else None,
                           "legacy_bank":detail["bank"],
                           "correction":"已记录银行实收时仍须按原学生明细分配。","contract":workflow.uid}
                    continue
                for line in confirmed["comparison"]["lines"]:
                    actual,matched=line["actual"],line["expected"]
                    line_uid=cash.vic_line_uid(uid,matched["component_uid"],actual["period"])
                    received=amounts.get(line_uid,0)
                    billed=actual["gross_cents"]
                    settled=state=="已收齐 · 已核销"
                    flags=classify(None,received,billed,today=self.today,reconciled=settled,
                                   uses_due_date=False,correction=bool(diff["pending"] or notes))
                    if detail["bank"]:
                        flags.add("unmatched")
                    yield {"key":"rcti:"+line_uid,"kind":"vic","reference":header["number"],"party":header["issuer"],
                           "student":matched.get("student_name") or matched["student_id"],"period":_period(actual),
                           "expected":matched["gross_cents"],"claimed":None,"billed":billed,"received":received,
                           "balance":billed-received,"flags":flags,"stage":state,"source":original_link,"cash_link":cash_link,
                           "date":header["date"],"notes":notes,"contract":workflow.uid,
                           "report_facts":{**matched,"academic_period":actual["period"]},
                           "confirmed_at":confirmed.get("confirmed_at"),
                           "detail_confirmed_at":confirmed.get("detail_confirmed_at"),"statement_gross":confirmed["gross_cents"],
                           "legacy_bank":detail["bank"],
                           "payments":[p for p in all_payments if p.get("line_uid")==line_uid],
                           "reconciliation":reconciliation if settled else None,
                           "correction":"RCTI 与 CRM 预计金额待核对。" if diff["pending"] else ""}

    def _unmatched(self, documents):
        reversals=defaultdict(int)
        returned=defaultdict(int)
        for row in self._events(cash.RETURN):
            reversals[row["receipt_uid"]]+=row["unallocated"]
            returned[row["receipt_uid"]]+=row["amount"]
        invoices=defaultdict(list)
        for row in documents:
            if row.get("cash_link"):
                invoices[row["cash_link"]].append(row)
        for p in self.db.execute(
            """SELECT p.uid,p.received_date,p.amount_cents,p.allocated_cents,p.external_reference,e.legal_name,a.after_json
                 FROM revenue_payments p JOIN revenue_audit_events a ON a.aggregate_uid=p.uid AND a.action=?
                 LEFT JOIN revenue_entities e ON e.id=p.revenue_entity_id
                WHERE p.status='confirmed' AND p.payment_direction='received' AND p.counterparty_kind='institution'
                  AND json_extract(a.after_json,'$.simulation')=? ORDER BY p.received_date DESC,p.id DESC""",
            (cash.BANK,self.sim),
        ):
            pending=p["amount_cents"]-p["allocated_cents"]-reversals[p["uid"]]
            if pending<=0:
                continue
            event=json.loads(p["after_json"])
            scope=event["scope"].split(":",1)
            ranked=[]
            if scope[0]=="vic":
                original=cash.ROOT+"?"+urlencode({"kind":"vic","target":scope[1]})
                ranked=invoices[original]
            else:
                scope_id=int(scope[1])
                for item in self._billed:
                    if item["revenue_entity_id"]==scope_id:
                        original=cash.ROOT+"?"+urlencode({"kind":"invoice","target":item["uid"]})
                        ranked.extend(invoices[original])
                original=ranked[0]["cash_link"] if ranked else ""
            due=sum(line["balance"] or 0 for line in ranked)
            excess=bool(ranked and all(line["billed"] is not None and line["balance"] is not None for line in ranked)
                        and pending>due)
            hints=[line for line in ranked if line["balance"]==pending
                   and (line.get("due") or line["kind"]=="vic")]
            suggestion=hints[0]["reference"] if len(hints)==1 else ""
            yield {"key":"bank:"+p["uid"],"kind":"bank","reference":p["external_reference"],
                   "party":p["legal_name"] or "维州教育局","student":"待分配","period":"银行流水",
                   "expected":None,"claimed":None,"billed":None,"received":p["amount_cents"]-returned[p["uid"]],
                   "balance":None,"unapplied":pending,"flags":{"unmatched"}|({"excess"} if excess else set()),
                   "stage":"疑似多付" if excess else "部分未匹配" if p["allocated_cents"] else "待匹配",
                   "source":original,"cash_link":original,"date":p["received_date"],"notes":[],
                   "payments":[],"suggestion":suggestion,"returned_unapplied":reversals[p["uid"]],
                   "bank_evidence":event.get("document_uid")}

    def rows(self):
        self.registry=confirmed_contracts(self.db,self.pilot,self.actor,active_schools=self.active_schools)
        workflows={workflow.uid:(workflow,terms) for _,workflow,terms in self._workflows()}
        issued_claims=set()
        self._billed=self._issued()
        self._claim_rows_cached=self._claim_rows()
        documents=list(self._invoice_rows(workflows,issued_claims))
        documents+=list(self._vic_rows(workflows))
        rows=documents+list(self._unmatched(documents))+list(self._candidate_rows(workflows,issued_claims))
        reviews=defaultdict(list)
        for review in self._events(REVIEW):
            reviews[review["subject"]].append(review)
        for row in rows:
            row["basis"]=_basis([
                row["key"],row["period"],row["expected"],row["claimed"],row["billed"],row["received"],
                row["balance"],row.get("due"),row.get("unapplied"),row.get("returned_unapplied"),
                row["stage"],row.get("correction"),row.get("reconciliation"),row.get("notes"),
                [p.get("allocation_uid") for p in row["payments"]],
            ])
            row["reviews"]=reviews[row["key"]]
            row["review_current"]=bool(row["reviews"] and row["reviews"][-1]["basis"]==row["basis"])
        return rows

    def review(self,subject,basis,note,key):
        if not isinstance(note,str) or not note.strip() or len(note)>600:
            raise ValueError("请填写不超过 600 字的更正或核对说明。")
        note=note.strip()
        payload={"subject":subject,"basis":basis,"note":note,"simulation":bool(self.sim)}
        def operation():
            current=next((row for row in self.rows() if row["key"]==subject),None)
            if not current or current["basis"]!=basis:
                raise ValueError("该笔对账资料已变更，请刷新后复核。")
            if not current["flags"] & {"overdue","receipt","short","excess","unmatched","correction"}:
                raise ValueError("请选择仍需核对的异常。")
            facts={field:current.get(field) for field in (
                "reference","expected","claimed","billed","received","balance","unapplied","correction","source",
            )}
            previous=current["reviews"][-1] if current["reviews"] else None
            return {**payload,"uid":new_uid("school-reconciliation-review"),"actor":self.actor,
                    "at":self.repo.now(),"after":facts,"before":previous["after"] if previous else None,
                    "previous":previous["uid"] if previous else None}
        with self.repo.fee_write_transaction():
            return self.repo.command(idempotency_key=key,command_type=REVIEW,aggregate_type="reconciliation_review",
                payload=payload,actor_user_id=self.actor,operation=operation)
