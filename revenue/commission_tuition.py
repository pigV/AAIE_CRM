"""Student-level, evidence-reviewed tuition bases for school commission."""
from datetime import date
from hashlib import sha256
import json
import re

from revenue.k12_tuition import resolve_annual_tuition
from revenue.money import aud_cents
from revenue.operational_visibility import RevenueOperationalVisibility
from revenue.repository import RevenueRepository, canonical_json, new_uid

ACTION = "school_commission_tuition_basis_reviewed"
PERIODS = {"year_1": "首年", "first_half_year": "首半年", "each_year": "当年", "whole_course": "全课程"}
GRADE_OPTIONS = ("Prep / Foundation", *(f"Year {n}" for n in range(1, 13)))
BASES = {"catalog": "官网或已核对的手录费表", "offer": "Offer 所列学费", "coe": "CoE 所列学费",
         "payable": "实际应付学费", "paid": "学校实际已收", "contract": "按合同单独核定金额"}


def _digest(value):
    return sha256(canonical_json(value).encode()).hexdigest()


def _text(form, key, limit=240):
    value = form.get(key, "")
    if not isinstance(value, str) or len(value.strip()) > limit:
        raise ValueError("学费资料无效或超长，请重新核对。")
    return value.strip()


def student_components(db, student_id):
    if not RevenueOperationalVisibility(db).is_student_visible(student_id):
        return []
    from coe_deferral import commission_start

    components = [dict(row) for row in db.execute(
        """SELECT ec.id,ec.uid,ec.coe_oshc_id,c.student_id,c.application_cycle_id,
                  coalesce(sc.school_id,a.school_id) AS school_id,
                  coalesce(sc.authority_state,'') AS course_authority,
                  coalesce(sc.course_kind,'main') AS kind,sc.id AS course_id,
                  coalesce(sc.course_name,'主课') AS course_name,coalesce(s.school_name,sc.authority_state) AS school_name,
                  a.id AS acceptance_id,oe.legacy_offer_id,
                  f.actual_commencement_date
             FROM revenue_enrolment_components ec
             JOIN revenue_commercial_cases c ON c.id=ec.commercial_case_id
             LEFT JOIN revenue_school_courses sc ON sc.enrolment_component_id=ec.id AND sc.status='active'
             LEFT JOIN cycle_final_acceptances a ON a.id=ec.final_acceptance_id
             LEFT JOIN offer_received_events oe ON oe.id=a.offer_received_event_id
             LEFT JOIN schools s ON s.id=coalesce(sc.school_id,a.school_id)
             LEFT JOIN revenue_commencement_facts f ON f.enrolment_component_id=ec.id AND f.status='confirmed'
            WHERE c.student_id=? AND ec.status IN ('active','completed') AND ec.component_kind='school'
              AND ((sc.course_kind='language' AND ec.source_id=sc.id)
                OR (a.acceptance_status='active' AND a.student_id=c.student_id
                    AND a.application_cycle_id=c.application_cycle_id))
            ORDER BY c.application_cycle_id, ec.id""", (student_id,)
    )]
    for component in components:
        component["deferred_start"] = commission_start(db, component["coe_oshc_id"])
    return components


def _document(db, student_id, document_id):
    return db.execute(
        """SELECT id,document_type FROM student_documents
            WHERE id=? AND student_id=? AND is_active=1
              AND coalesce(document_status,'active')='active' AND voided_at IS NULL""",
        (document_id, student_id),
    ).fetchone()


def _grade(value):
    if value in GRADE_OPTIONS:
        return value
    if (value or "").casefold() in {"prep", "foundation", "kindergarten", "prep / foundation"}:
        return "Prep / Foundation"
    return ""


def campus_for_year(db, component, year):
    rows = db.execute(
        """SELECT DISTINCT trim(campus_key) FROM student_school_enrolments
            WHERE student_id=? AND school_id=? AND application_cycle_id=?
              AND status IN ('active','ended') AND coalesce(campus_key,'')<>''
              AND start_date<=? AND (end_date IS NULL OR end_date>=?)""",
        (component["student_id"],component["school_id"],component["application_cycle_id"],
         f"{year}-12-31",f"{year}-01-01"),
    ).fetchall()
    return rows[0][0] if len(rows)==1 else None


def source_revision(component, sources):
    inputs = [component["uid"],component["school_id"],component["course_id"],
              component["acceptance_id"],component["application_cycle_id"],
              component["actual_commencement_date"],sources]
    if component.get("deferred_start"):
        inputs.append([component["coe_oshc_id"], component["deferred_start"]])
    return _digest(inputs)


def _source_rows(db, component, year, grade, period):
    from revenue.course_commissions import evidence_current

    catalog = None
    if component["kind"] == "main" and period in {"year_1", "each_year"} and component["school_id"] and grade:
        catalog = resolve_annual_tuition(db, component["school_id"], year, grade,
                                          campus=campus_for_year(db,component,year))
    evidence = []
    if component["kind"] == "language" and period == "whole_course":
        for row in db.execute(
            """SELECT t.uid,t.tuition_cents,e.evidence_snapshot,e.document_id,d.sha256
                 FROM revenue_tuition_facts t
                 JOIN revenue_school_course_evidence e ON e.course_id=? AND e.document_id=t.evidence_document_id
                 JOIN revenue_documents d ON d.id=e.document_id
                WHERE t.enrolment_component_id=? AND t.status='active' AND t.currency_code='AUD'
                  AND t.academic_period='whole_course' AND t.fee_component='language_tuition'""",
            (component["course_id"], component["id"]),
        ):
            values = json.loads(row["evidence_snapshot"])["values"]
            if str(values.get("start_date") or "")[:4] != str(year):
                continue
            current = evidence_current(db, component["course_id"], row["document_id"])
            evidence.append({"kind":"coe", "cents":row["tuition_cents"], "document_id":row["document_id"],
                             "digest":row["sha256"], "current":current, "record":row["uid"]})
        return {"catalog":catalog, "documents":evidence}

    if component["kind"] == "main" and period in {"year_1", "each_year"}:
        rows = db.execute(
            """SELECT a.id,a.aggregate_uid,a.after_json FROM revenue_audit_events a
                WHERE a.action='student_intake_tuition_source_saved'
                  AND json_extract(a.after_json,'$.student_id')=?
                  AND json_extract(a.after_json,'$.school_id')=?
                  AND (json_extract(a.after_json,'$.acceptance_id')=?
                       OR (a.aggregate_type='offer_intake_tuition' AND a.aggregate_uid=?))
                ORDER BY a.id DESC""",
            (component["student_id"], component["school_id"], component["acceptance_id"],
             str(component["legacy_offer_id"])),
        )
        seen = set()
        for row in rows:
            source = json.loads(row["after_json"])
            identity = (source["kind"], row["aggregate_uid"])
            if identity in seen:
                continue
            seen.add(identity)
            values = source["values"]
            if values["year"] != year or _grade(values["grade"]) != grade:
                continue
            if source["kind"] == "coe":
                from final_school_coe import current_school_coe_rows

                active = any(item["acceptance_id"]==component["acceptance_id"]
                             and str(item["coe_id"])==row["aggregate_uid"]
                             for item in current_school_coe_rows(db,(component["application_cycle_id"],),include_ended=True))
            else:
                active = component["legacy_offer_id"] is not None and str(component["legacy_offer_id"]) == row["aggregate_uid"]
            evidence.append({"kind":source["kind"], "cents":values["cents"],
                             "document_id":source["document_id"], "digest":source["sha256"],
                             "current":bool(active), "record":row["aggregate_uid"]})
    if component["kind"] == "main" and period in {"year_1", "each_year"}:
        fact_periods = ("year_1", "first_year") if period == "year_1" else (f"annual_{year}", f"year_{year}")
        facts = db.execute(
            """SELECT t.uid,t.tuition_cents,t.evidence_document_id,d.sha256,
                      coalesce((SELECT sum(amount_cents) FROM revenue_tuition_adjustments
                                WHERE tuition_fact_id=t.id AND commission_effect='reduces_base'),0) AS reduction,
                      (SELECT after_json FROM revenue_audit_events a WHERE a.aggregate_uid=t.uid
                        AND a.action IN ('student_intake_tuition_linked','first_year_tuition_amount_corrected')
                        AND json_extract(a.after_json,'$.intake_year') IS NOT NULL
                        ORDER BY a.id DESC LIMIT 1) AS metadata
                 FROM revenue_tuition_facts t JOIN revenue_documents d ON d.id=t.evidence_document_id
                WHERE t.enrolment_component_id=? AND t.status='active' AND t.currency_code='AUD'
                  AND t.authority_level IN ('official','manual') AND t.academic_period IN (?,?)
                ORDER BY t.id""", (component["id"], *fact_periods),
        )
        reviewed = [dict(row) for row in facts
                    if row["metadata"] and (meta := json.loads(row["metadata"]))["intake_year"] == year
                    and _grade(meta.get("intake_grade","")) == grade]
    else:
        reviewed = []
    return {"catalog":catalog, "documents":evidence, "reviewed_facts":reviewed}


def contract_choices(db, component, simulation):
    from revenue.institution_contract_versions import period as version_period, versions
    from revenue.state_school_commission import school_commission_assignment

    school = component["school_id"]
    sector, state = school_commission_assignment(db).get(school, ("", component["course_authority"]))
    target = ("authority", state) if state and (sector == "public" or school is None) else ("school", school)
    choices = []
    for item in versions(db, target, simulation):
        terms = item["terms"]
        if not terms:
            continue
        rcti = terms.get("payment_mode") == "rcti_quarterly"
        if component["kind"] == "language":
            rule = (terms.get("course_rules") or {}).get("language")
            verified_rcti_bonus = (rcti and target == ("authority", "VIC")
                                   and terms.get("rates", {}).get("english_bonus", 0) > 0)
            if not verified_rcti_bonus and (
                not rule or rule.get("target") != list(target) or rule.get("pdf_sha256") != item["sha256"]
            ):
                continue
            period = "whole_course"
        else:
            period = {"first_year":"year_1"}.get(terms["period"],terms["period"])
        if terms.get("payment_mode") == "nsw_claims_only":
            continue
        allowed = ("paid",) if rcti else (
            ("offer", "contract") if target==("school",854) and component["kind"]=="main" else tuple(BASES))
        choices.append({"uid":item["uid"],"revision":terms["revision"],"dates":version_period(item),
                        "period":period,"allowed":allowed,"target":target,"rcti":rcti})
    if component["kind"] == "main" and target[0]=="school":
        rows=db.execute(
            """SELECT r.uid,r.effective_from,r.effective_to,s.canonical_json
                 FROM revenue_commission_rule_versions r JOIN revenue_rule_snapshots s ON s.id=r.rule_snapshot_id
                 JOIN revenue_contract_versions v ON v.id=r.contract_version_id
                WHERE r.status='active' AND v.status='active'
                  AND json_extract(s.canonical_json,'$.school_id')=?
                  AND json_extract(s.canonical_json,'$.pilot_simulation')=?
                  AND r.version_no=(SELECT MAX(latest.version_no) FROM revenue_commission_rule_versions latest
                                     WHERE latest.contract_version_id=v.id AND latest.status='active')""", (school,int(simulation)))
        for uid,start,end,raw in rows:
            rule=json.loads(raw)
            period={"first_year":"year_1"}.get(rule.get("tuition_period","first_year"),rule.get("tuition_period","first_year"))
            choices.append({"uid":uid,"revision":uid,"dates":(start,end),"period":period,
                            "allowed":tuple(key for key in BASES if key!="paid"),"target":target})
    return choices


def history(db, component_uid, year, period, simulation):
    return [dict(row) for row in db.execute(
        """SELECT after_json,occurred_at FROM revenue_audit_events
            WHERE action=? AND aggregate_type='school_commission_tuition'
              AND json_extract(after_json,'$.component')=?
              AND json_extract(after_json,'$.year')=? AND json_extract(after_json,'$.period')=?
              AND json_extract(after_json,'$.simulation')=?
            ORDER BY id DESC""", (ACTION,component_uid,year,period,int(simulation)),
    )]


def _record_for(db, component, year, period, simulation):
    rows=history(db,component["uid"],year,period,simulation)
    return json.loads(rows[0]["after_json"]) if rows else None


def _review_date(component, year, period, submitted_day):
    day=date.fromisoformat(submitted_day)
    deferred_start = component.get("deferred_start")
    if deferred_start:
        start = date.fromisoformat(deferred_start)
        if (period == "each_year" and day < start) or (period != "each_year" and day != start):
            raise ValueError("延期后按当前 CoE 的课程开始日期核对计佣学费。")
    started=deferred_start or component["actual_commencement_date"]
    if day.year!=year:
        raise ValueError("适用日期须属于所选学费年度。")
    if started and (day.isoformat()<started or (period!="each_year" and day.year!=int(started[:4]))):
        raise ValueError("所选年度或日期与已确认开课日期不一致。")
    return day.isoformat()


def _contract_applies(item, effective_day):
    # RCTI uses the initial offer date, which the existing Victorian eligibility check verifies.
    return item.get("rcti", False) or item["dates"][0] <= effective_day <= (item["dates"][1] or "9999-12-31")


def _select_amount(basis, sources, payable, paid, form):
    if basis=="catalog":
        catalog=sources["catalog"] or {}
        if catalog.get("status")=="resolved":
            return catalog["cents"]
    elif basis in {"offer","coe"}:
        document_id=_text(form,"source_document")
        documents=[item for item in sources["documents"]
                   if item["kind"]==basis and item["current"] and str(item["document_id"])==document_id]
        if len(documents)==1:
            return documents[0]["cents"]
    elif basis=="payable" and payable is not None:
        return payable["cents"]
    elif basis=="paid" and paid is not None:
        return paid["cents"]
    elif basis=="contract":
        return aud_cents(_text(form,"contract_amount",32))
    raise ValueError("所选依据缺少已核实金额、原件或学校付款凭证。")


def can_confirm_tuition(connection, actor_id):
    return connection.execute(
        "SELECT 1 FROM users WHERE id=? AND lower(username)='sonnyz' AND is_active=1 AND deleted_at IS NULL",
        (actor_id,),
    ).fetchone() is not None


def save_review(db, student_id, simulation, actor, form):
    if not can_confirm_tuition(db, actor):
        raise PermissionError("仅佣金核对负责人可以确认计佣学费。")
    if not isinstance(simulation, bool):
        raise ValueError("当前计佣环境无效。")
    component_uid=_text(form,"component")
    component=next((row for row in student_components(db,student_id) if row["uid"]==component_uid),None)
    if not component:
        raise ValueError("课程不属于此学生，或当前入学项目已失效。")
    year, grade, period = _text(form,"fee_year"), _text(form,"grade"), _text(form,"period")
    if not re.fullmatch(r"20\d{2}",year) or period not in PERIODS:
        raise ValueError("请选择学费年度及周期。")
    if ((component["kind"]=="language" and (grade or period!="whole_course"))
            or (component["kind"]=="main" and grade not in GRADE_OPTIONS)):
        raise ValueError("核对主课须选择已确认年级；语言课按独立全课程核对。")
    year=int(year)
    day=_review_date(component,year,period,_text(form,"effective_on"))
    selected=_text(form,"contract")
    reason,msg_ref=_text(form,"review_reason",600),_text(form,"clause_reference",600)
    basis=_text(form,"basis")
    if not reason or _text(form,"reviewed")!="1":
        raise ValueError("请确认已核对差异及资料，并填写核对或更正原因。")
    if basis and not msg_ref:
        raise ValueError("请填写学费依据对应的已确认合同条款。")
    token=_text(form,"idempotency_key")
    request={**form,"student_id":str(student_id),"simulation":simulation}

    def operation():
        previous=_record_for(db,component,year,period,simulation)
        if (previous or {}).get("uid","")!=_text(form,"previous_revision"):
            raise ValueError("学费审核已更新，请刷新后再确认。")
        sources=_source_rows(db,component,year,grade,period)
        if _text(form,"source_revision")!=source_revision(component,sources):
            raise ValueError("学费来源已更新，请刷新后核对差异。")
        amounts={}
        for kind in ("payable","paid"):
            raw=_text(form,kind+"_amount",32)
            reference=_text(form,kind+"_reference")
            if raw:
                if not reference:
                    raise ValueError("实际应付和实付金额须各自填写学校凭证来源。")
                document_id=_text(form,kind+"_document",18)
                if document_id and (not document_id.isdecimal() or not _document(db,student_id,int(document_id))):
                    raise ValueError("关联凭证须是本学生仍有效的 CRM 附件。")
                amounts[kind]={"cents":aud_cents(raw),"reference":reference,
                               "document_id":int(document_id) if document_id else None}
            elif reference:
                raise ValueError("已填写凭证来源，请填入相应金额。")
        contract=next((item for item in contract_choices(db,component,simulation) if item["uid"]==selected
                       and item["period"]==period and _contract_applies(item,day)),None)
        if basis:
            if not contract or basis not in contract["allowed"]:
                raise ValueError("该金额依据尚未获适用合同确认。")
            if contract["revision"]!=_text(form,"contract_revision"):
                raise ValueError("合同版本已变更，请重新核对。")
            cents=_select_amount(basis,sources,amounts.get("payable"),amounts.get("paid"),form)
            if cents<=0:
                raise ValueError("正式计佣学费须大于零。")
        else:
            cents=None
        return {"uid":new_uid("tuition-basis"),"student_id":str(student_id),"component":component_uid,
                "year":year,"period":period,"grade":grade,"simulation":bool(simulation),
                "effective_on":day,"source_revision":source_revision(component,sources),"sources":sources,
                "amounts":amounts,"cents":cents,"basis":basis,
                "source_document":_text(form,"source_document"),"contract_uid":contract["uid"] if contract else "",
                "contract_revision":contract["revision"] if contract else "",
                "clause_reference":msg_ref,"review_reason":reason,
                "previous_revision":(previous or {}).get("uid")}

    return RevenueRepository(db).command(
        idempotency_key=token,command_type=ACTION,aggregate_type="school_commission_tuition",
        payload=request,actor_user_id=actor,operation=operation,
    )


def confirmed_basis(db, component_uid, year, period, contract_uid, revision, simulation, *, grade=None):
    row=db.execute(
        """SELECT c.student_id FROM revenue_enrolment_components ec
           JOIN revenue_commercial_cases c ON c.id=ec.commercial_case_id WHERE ec.uid=?""",
        (component_uid,),
    ).fetchone()
    if not row:
        return None
    component=next((r for r in student_components(db,row[0]) if r["uid"]==component_uid),None)
    if not component:
        return None
    review=_record_for(db,component,year,period,simulation)
    if (not review or not review["cents"] or review["contract_uid"]!=contract_uid
            or review["contract_revision"]!=revision or (grade is not None and review["grade"]!=grade)):
        return None
    try:
        day=_review_date(component,year,period,review["effective_on"])
    except ValueError:
        return None
    if not any(item["uid"]==contract_uid and item["revision"]==revision and item["period"]==period
               and review["basis"] in item["allowed"] and _contract_applies(item,day)
               for item in contract_choices(db,component,simulation)):
        return None
    for item in review["amounts"].values():
        if item.get("document_id") and not _document(db,component["student_id"],item["document_id"]):
            return None
    current=_source_rows(db,component,year,review["grade"],period)
    if review["source_revision"]!=source_revision(component,current):
        return None
    return {"uid":review["uid"],"component":component_uid,"year":year,"period":period,
            "grade":review["grade"],"cents":review["cents"],"source_type":"confirmed_contract_tuition",
            "basis":review["basis"],"contract_uid":contract_uid,"contract_revision":revision,
            "clause_reference":review["clause_reference"]}
