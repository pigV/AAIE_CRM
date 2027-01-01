"""Evidence-backed school commission history without posting live receivables."""

from datetime import date
from hashlib import sha256
import json
import re
import unicodedata

from revenue.money import aud_cents
from revenue.operational_visibility import RevenueOperationalVisibility
from revenue.repository import new_uid
from revenue.school_commencement import can_confirm_coe
from revenue.services import RevenueService
from revenue.uploads import discard_unregistered_upload, stage_revenue_upload

ROOT = "/revenue/school-commission-history"
BATCH = "school_commission_history_document_saved"
EVIDENCE = "school_commission_history_evidence_saved"
REVIEW = "school_commission_history_period_reviewed"
DOCUMENT_KIND = "school_commission_history_evidence"
STATES = {"pending": "待核对", "claimed": "已申领", "paid": "已到账", "unclaimed": "未申领"}
KINDS = {"rcti": "维州 RCTI", "invoice": "旧佣金发票", "statement": "学校结算单", "clearance": "未申领核对凭证"}
EVIDENCE_KINDS = {"detail": "学生结算明细", "claim": "申领回执／校方确认", "bank": "公司银行入账凭证"}


def reference_key(value):
    return "".join(ch for ch in unicodedata.normalize("NFKC",str(value or "")).upper() if ch.isalnum())


def _field(form, name, *, required=True, limit=240):
    value = form.get(name,"")
    if not isinstance(value,str) or len(value.strip()) > limit or required and not value.strip():
        raise ValueError("请填写完整的历史凭证资料。")
    return value.strip()


def _date(value):
    try:
        day = date.fromisoformat(value)
    except ValueError:
        raise ValueError("请填写有效的凭证日期。") from None
    if day > date.today():
        raise ValueError("历史凭证日期不能晚于今天。")
    return day.isoformat()


def _money(form, name):
    value = aud_cents(_field(form,name,limit=32))
    if value <= 0:
        raise ValueError("金额须大于零。")
    return value


def _integer(form, name, minimum, maximum):
    raw = _field(form,name,limit=10)
    if not re.fullmatch(r"[0-9]+",raw) or not minimum <= int(raw) <= maximum:
        raise ValueError("学校、年度或期次无效。")
    return int(raw)


def _events(db, action, simulation, *, batch=None, student=None, as_of=None):
    # Student reviews are revisions of the same scope. Other events are append-only evidence.
    rows = db.execute(
        """SELECT a.after_json,a.occurred_at FROM revenue_audit_events a
            WHERE a.action=? AND json_extract(a.after_json,'$.simulation')=?
              AND (? IS NULL OR json_extract(a.after_json,'$.batch_uid')=?)
              AND (? IS NULL OR json_extract(a.after_json,'$.student_id')=?)
            ORDER BY a.id DESC""",
        (action,int(simulation),batch,batch,student,student),
    )
    from dashboard_business_time import business_date_iso

    return [json.loads(row[0]) for row in rows
            if as_of is None or ((day:=business_date_iso(row[1])) and day<=as_of)]


def latest_reviews(db, simulation, *, student=None, as_of=None):
    revisions = {}
    for row in _events(db,REVIEW,simulation,student=student,as_of=as_of):
        revisions.setdefault(row["scope_id"],row)
    return list(revisions.values())


def can_view_document(db, document_uid, simulation):
    return bool(db.execute(
        """SELECT 1 FROM revenue_audit_events WHERE action IN (?,?)
              AND json_extract(after_json,'$.simulation')=?
              AND json_extract(after_json,'$.document_uid')=? LIMIT 1""",
        (BATCH,EVIDENCE,int(simulation),document_uid),
    ).fetchone())


def explicitly_unclaimed(db, row, simulation):
    from revenue.commission_receivables import scope

    current = scope(row)
    return any(item["state"]=="unclaimed" and item["commission_year"]==current.year
               and item["instalment_no"]==current.phase and current.overlaps(scope(item))
               for item in latest_reviews(db,simulation,student=current.student))


def confirmed_reservations(db, student, simulation):
    from revenue.commission_receivables import scope

    return [scope(row) for row in latest_reviews(db,simulation,student=student)
            if row["state"] in {"claimed","paid"}]


def historical_rcti(db, issuer, number, simulation, *, digest=None):
    from revenue.vic_rcti_reconciliation import VIC_ISSUER_ABN

    key = reference_key(number) if str(issuer)==VIC_ISSUER_ABN else ""
    return any(row["kind"]=="rcti" and ((key and row["number_key"]==key) or row["sha256"]==digest)
               for row in _events(db,BATCH,simulation))


def historical_bank(db, simulation, *, reference=None, digest=None):
    key = reference_key(reference)
    return any(item["kind"]=="bank" and ((key and reference_key(item["reference"])==key)
                                        or (digest and item["sha256"]==digest))
               for item in _events(db,EVIDENCE,simulation))


def _existing_bank_credit(db, simulation, reference, digest):
    from revenue.vic_rcti_reconciliation import RECEIPT_ACCOUNT, RECEIPT_KIND

    key = reference_key(reference)
    vic = db.execute(
        """SELECT bank.account,bank.transaction_ref,d.sha256 FROM revenue_vic_rcti_bank bank
            LEFT JOIN revenue_documents d ON bank.account=? AND d.document_kind=?
                  AND bank.transaction_ref=CAST(d.id AS TEXT)
           WHERE bank.simulation=?""",
        (RECEIPT_ACCOUNT,RECEIPT_KIND,int(simulation)),
    )
    if any(sha==digest or not account.startswith("~") and reference_key(ref)==key for account,ref,sha in vic):
        return True
    return any(sha==digest or reference_key(ref)==key for ref,sha in db.execute(
        """SELECT p.external_reference,d.sha256 FROM revenue_payments p LEFT JOIN revenue_documents d
                  ON d.id=p.evidence_document_id
            WHERE p.counterparty_kind='institution' AND p.payment_direction='received' AND p.status='confirmed'"""
    ))


def _live_rcti_exists(db, number, simulation, digest):
    from revenue.vic_rcti_reconciliation import VIC_ISSUER_ABN

    key = reference_key(number)
    return any(sha==digest or issuer==VIC_ISSUER_ABN and reference_key(ref)==key
               for ref,issuer,sha in db.execute(
        """SELECT number_key,issuer_key,pdf_sha FROM revenue_vic_rcti WHERE simulation=?
           UNION ALL SELECT json_extract(v.value,'$.number_key'),json_extract(v.value,'$.issuer_key'),
                            json_extract(v.value,'$.pdf_sha') FROM revenue_vic_rcti r,
                            json_each(r.review_json,'$.previous_versions') v WHERE r.simulation=?""",
        (int(simulation),int(simulation)),
    ))


class SchoolCommissionHistory:
    def __init__(self, repository, actor, simulation):
        self.repo = repository
        self.db = repository.connection
        self.actor = actor
        self.simulation = bool(simulation)
        self.service = RevenueService(repository)

    def _write(self):
        if not can_confirm_coe(self.db,self.actor):
            raise PermissionError("仅指定佣金核对账号可以确认历史凭证。")

    def batches(self, *, as_of=None):
        return _events(self.db,BATCH,self.simulation,as_of=as_of)

    def batch(self, uid):
        for row in self.batches():
            if row["uid"]==uid:
                return row
        raise LookupError("找不到历史佣金凭证。")

    def evidence(self, uid):
        return _events(self.db,EVIDENCE,self.simulation,batch=uid)

    def reviews(self, uid):
        return [row for row in latest_reviews(self.db,self.simulation) if row["batch_uid"]==uid]

    def revisions(self, uid):
        return _events(self.db,REVIEW,self.simulation,batch=uid)

    def document(self, batch_uid, uid):
        batch = self.batch(batch_uid)
        for item in [batch,*self.evidence(batch_uid)]:
            if item["document_uid"]==uid:
                return self.repo.require_by_uid("revenue_documents",uid),item["filename"]
        raise LookupError("此凭证不属于当前批次。")

    def _store(self, root, upload, values, action, token, prepare, *, extensions):
        if not str(token or "").strip():
            raise ValueError("请刷新页面后重新提交。")
        payload = {**values,"sha256":sha256(upload.data).hexdigest()}
        staged = None
        def operation():
            nonlocal staged
            staged = stage_revenue_upload(root,upload,extensions)
            uid = new_uid("commission-history")
            document = self.service.register_document(DOCUMENT_KIND,str(staged.path),staged.sha256,staged.mime_type,
                                                      staged.size_bytes,"upload",self.actor,f"history-document:{uid}")
            return {**payload,"uid":uid,"document_uid":document["uid"],"filename":staged.original_filename}
        try:
            with self.repo.fee_write_transaction():
                existing = prepare(payload)
                if existing:
                    return existing
                return self.repo.command(idempotency_key=token,command_type=action,aggregate_type="school_commission_history",
                                         payload=payload,actor_user_id=self.actor,operation=operation)
        except BaseException:
            if staged:
                discard_unregistered_upload(staged)
            raise

    def register(self, root, upload, form, token):
        from revenue.vic_rcti_reconciliation import read_pdf, _identity, _amounts, VIC_ISSUER_ABN

        self._write()
        if not isinstance(upload.data,bytes) or not 0 < len(upload.data) <= 20*1024*1024:
            raise ValueError("原件须为有效文件，且不超过 20 MB。")
        kind = _field(form,"kind",limit=20)
        if kind not in KINDS:
            raise ValueError("请选择历史凭证类型。")
        if kind=="rcti":
            header = read_pdf(upload.data)
            issuer,number = _identity(header)
            if issuer!=VIC_ISSUER_ABN or not number:
                raise ValueError("此 PDF 无法核实维州教育厅、ABN 和 RCTI 编号。")
            values = {"payer":header["issuer"],"number":number,"issued_on":_date(header["date"]),
                      "school_id":None,**_amounts(header)}
        else:
            school_id = _integer(form,"school_id",1,999999999)
            school = self.db.execute("SELECT school_name FROM schools WHERE id=? AND deleted_at IS NULL",(school_id,)).fetchone()
            if not school:
                raise ValueError("请选择 CRM 学校。")
            values = {"payer":_field(form,"payer"),"school":school[0],"school_id":school_id,
                      "number":_field(form,"number",limit=100),"issued_on":_date(_field(form,"issued_on",limit=10)),
                      "gross_cents":0 if kind=="clearance" else _money(form,"gross")}
        number_key = reference_key(values["number"])
        if not number_key:
            raise ValueError("必须填写可用于防重的原始单号。")
        settlement_period = _field(form,"settlement_period",required=False,limit=80)
        if not settlement_period and kind=="rcti":
            term = re.match(r"^(20[0-9]{2})T([1-4])(?=[_-]|$)",values["number"])
            settlement_period = f"{term[1]} T{term[2]}" if term else ""
        values.update(kind=kind,number_key=number_key,simulation=self.simulation,settlement_period=settlement_period)

        def prepare(payload):
            if kind=="rcti" and _live_rcti_exists(self.db,values["number"],self.simulation,payload["sha256"]):
                raise ValueError("维州 RCTI 对账中已有此单号，请使用原记录。")
            for existing in self.batches():
                if (existing["sha256"]==payload["sha256"] and
                        all(existing.get(name)==value for name,value in values.items())):
                    return existing
                if (existing["sha256"]==payload["sha256"] or existing["number_key"]==number_key and
                        (existing["kind"]==kind=="rcti" or existing["school_id"]==values["school_id"])):
                    raise ValueError("已有同原件或同学校单号，需核对原批次。")
        return self._store(root,upload,values,BATCH,token,prepare,extensions={".pdf"})

    def attach(self, root, batch_uid, upload, form, token):
        self._write()
        self.batch(batch_uid)
        if not isinstance(upload.data,bytes) or not 0 < len(upload.data) <= 20*1024*1024:
            raise ValueError("辅助凭证须为有效文件，且不超过 20 MB。")
        kind = _field(form,"kind",limit=20)
        if kind not in EVIDENCE_KINDS:
            raise ValueError("请选择学生明细、申领回执或银行入账凭证。")
        values = {"kind":kind,"batch_uid":batch_uid,"simulation":self.simulation,
                  "reference":_field(form,"reference",limit=100)}
        if kind=="bank":
            if form.get("incoming")!="1":
                raise ValueError("请核对是学校或教育局付给本公司的银行贷方入账。")
            values.update(credit_cents=_money(form,"gross"),received_on=_date(_field(form,"received_on",limit=10)))

        def prepare(payload):
            if any(item["sha256"]==payload["sha256"] for item in self.batches()):
                raise ValueError("辅助凭证须与单据原件区分，请提交相应明细或银行凭证。")
            for existing in _events(self.db,EVIDENCE,self.simulation):
                same_file = existing["sha256"]==payload["sha256"]
                same_bank = (existing["kind"]==kind=="bank"
                             and reference_key(existing["reference"])==reference_key(values["reference"]))
                if same_file and all(existing.get(name)==value for name,value in values.items()):
                    return existing
                if same_file or same_bank:
                    raise ValueError("凭证或银行流水号已用于另一记录，请核对原件及已分配金额。")
            if kind=="bank" and _existing_bank_credit(self.db,self.simulation,values["reference"],payload["sha256"]):
                raise ValueError("现有学校正式收款已使用该流水或原件，请核对原到账。")
        return self._store(root,upload,values,EVIDENCE,token,prepare,extensions={".pdf",".csv",".png",".jpg",".jpeg"})

    def _student_period(self, batch, form):
        student = _field(form,"student_id",limit=32)
        school = _integer(form,"school_id",1,999999999)
        year = _integer(form,"year",1900,date.today().year)
        phase = _integer(form,"phase",0,24)
        visibility = RevenueOperationalVisibility(self.db)
        if not visibility.is_student_visible(student):
            raise ValueError("该学生档案不可用于历史核对。")
        linked = self.db.execute(
            """SELECT school_name FROM schools s WHERE s.id=? AND s.deleted_at IS NULL AND (
               EXISTS(SELECT 1 FROM student_school_enrolments e WHERE e.student_id=? AND e.school_id=s.id)
               OR EXISTS(SELECT 1 FROM cycle_final_acceptances a WHERE a.student_id=? AND a.school_id=s.id)
               OR EXISTS(SELECT 1 FROM revenue_school_courses r JOIN revenue_commercial_cases c
                         ON c.id=r.commercial_case_id WHERE c.student_id=? AND r.school_id=s.id))""",
            (school,student,student,student),
        ).fetchone()
        if not linked or batch["school_id"] not in {None,school}:
            raise ValueError("学生与所选学校或历史单据的付款范围不匹配。")
        if batch["kind"]=="rcti":
            from revenue.state_school_commission import school_commission_assignment

            if school_commission_assignment(self.db).get(school)!=("public","VIC"):
                raise ValueError("维州 RCTI 明细只能对应维州公校。")
        component = _field(form,"component_uid",required=False,limit=100)
        kind,course = "main","主课"
        if component:
            row = self.db.execute(
                """SELECT coalesce(sc.course_kind,'main'),sc.course_name
                   FROM revenue_enrolment_components ec JOIN revenue_commercial_cases c ON c.id=ec.commercial_case_id
                   LEFT JOIN revenue_school_courses sc ON sc.enrolment_component_id=ec.id
                   LEFT JOIN cycle_final_acceptances fa ON fa.id=ec.final_acceptance_id
                   LEFT JOIN student_school_enrolments e ON e.id=ec.school_enrolment_id
                  WHERE ec.uid=? AND c.student_id=? AND ec.component_kind='school'
                    AND coalesce(sc.school_id,fa.school_id,e.school_id)=?""",
                (component,student,school),
            ).fetchone()
            if not row:
                raise ValueError("课程与所选学生或学校不匹配。")
            kind,recorded = row
            course = recorded or ("语言课" if kind=="language" else "主课")
        elif not self.db.execute(
            """SELECT 1 FROM student_school_enrolments WHERE student_id=? AND school_id=?
               UNION ALL SELECT 1 FROM cycle_final_acceptances WHERE student_id=? AND school_id=?
               UNION ALL SELECT 1 FROM revenue_school_courses sc JOIN revenue_commercial_cases c
                          ON c.id=sc.commercial_case_id
                          WHERE c.student_id=? AND sc.school_id=? AND sc.course_kind='main' LIMIT 1""",
            (student,school,student,school,student,school),
        ).fetchone():
            raise ValueError("该学校仅有关联语言课，请填写准确的课程记录编号。")
        return {"student_id":student,"school_id":school,"school":linked[0],"course_kind":kind,"course":course,
                "component_uid":component or f"history:{student}:{school}:main","commission_year":year,
                "instalment_no":phase or None,
                "academic_period":f"annual_{year}_instalment_{phase}" if phase else f"annual_{year}"}

    def save_period(self, batch_uid, form, token):
        from revenue.commission_receivables import conflicts, legacy_reservations, scope

        self._write()
        batch = self.batch(batch_uid)
        period = self._student_period(batch,form)
        state = _field(form,"state",limit=12)
        note = _field(form,"note",limit=600)
        if state not in STATES or form.get("reviewed")!="1":
            raise ValueError("请核对学生、学校、年度、期次和证据后确认。")
        payload = {**period,"batch_uid":batch_uid,"state":state,"note":note,
                   "simulation":self.simulation,"form":dict(form)}

        def operation():
            revisions = self.reviews(batch_uid)
            identity = scope(period)
            current = next((r for r in revisions if scope(r)==identity),None)
            prior_uid = _field(form,"previous_revision",required=False,limit=100)
            if (current or {}).get("uid","") != prior_uid:
                raise ValueError("历史核对结果已更新，请重新打开该期记录。")
            evidence = {item["uid"]:item for item in self.evidence(batch_uid)}
            amount, credits = 0,{}
            if state in {"claimed","paid"}:
                if batch["kind"]=="clearance":
                    raise ValueError("未申领核对凭证不能确认已申领。")
                amount = _money(form,"gross")
                proof = evidence.get(_field(form,"detail_uid",required=False,limit=100))
                if batch["kind"]=="rcti" and (not proof or proof["kind"]!="detail"):
                    raise ValueError("公司汇总 RCTI 缺少已核对的学生分配明细。")
                if batch["kind"]=="invoice":
                    claim_proof = evidence.get(_field(form,"claim_uid",required=False,limit=100))
                    if not claim_proof or claim_proof["kind"]!="claim":
                        raise ValueError("旧发票须配申领回执或校方确认，才能标记已申领。")
                if current:
                    credits = dict(current.get("bank_allocations",{}))
                bank_uid = _field(form,"bank_uid",required=False,limit=100)
                if bank_uid:
                    credit = evidence.get(bank_uid)
                    if not credit or credit["kind"]!="bank":
                        raise ValueError("请选择当前批次中已核对的公司银行入账凭证。")
                    credits[bank_uid] = _money(form,"bank_amount")
                elif _field(form,"bank_amount",required=False,limit=32):
                    raise ValueError("请同时选择银行凭证。")
                if amount+sum(x["gross_cents"] for x in revisions if x!=current)>batch["gross_cents"]:
                    raise ValueError("学生分配合计不能超过原单据总额。")
                for key,cents in credits.items():
                    allocated = sum(x.get("bank_allocations",{}).get(key,0) for x in revisions if x!=current)
                    if cents+allocated>evidence[key]["credit_cents"]:
                        raise ValueError("学生到账分配合计不能超过银行实收。")
                received = sum(credits.values())
                if received>amount or (state=="paid")!=(received==amount):
                    raise ValueError("到账不能超过该期金额；收齐才标记已到账。")
            if state=="unclaimed" and batch["kind"]!="clearance":
                raise ValueError("未申领必须有单独核对凭证。")
            if state!="pending":
                occupied = legacy_reservations(self.db,period["student_id"],self.simulation,include_history=False)
                occupied += [scope(r) for r in latest_reviews(self.db,self.simulation,student=period["student_id"])
                             if r!=current and r["state"] in {"claimed","paid","unclaimed"}]
                if conflicts(period,occupied):
                    raise ValueError("同一学生、学校、课程、年度及期次已有记录，请核对原记录。")
            return {**period,"batch_uid":batch_uid,"simulation":self.simulation,"state":state,
                    "gross_cents":amount,"bank_allocations":credits,"received_cents":sum(credits.values()),
                    "scope_id":(current or {}).get("scope_id") or new_uid("commission-history-period"),
                    "uid":new_uid("commission-history-revision"),"previous_revision":prior_uid,
                    "detail_uid":form.get("detail_uid",""),"claim_uid":form.get("claim_uid",""),
                    "note":note,"actor":self.actor,"reviewed_at":self.repo.now()}

        with self.repo.fee_write_transaction():
            return self.repo.command(idempotency_key=token,command_type=REVIEW,
                                     aggregate_type="school_commission_history",payload=payload,
                                     actor_user_id=self.actor,operation=operation)
