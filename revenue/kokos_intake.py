"""Protected Master Agent onboarding and statement review for KOKOS."""

from datetime import date
from hashlib import sha256
from io import BytesIO
import json
from urllib.parse import quote, urlencode

from pypdf import PdfReader
from pypdf.errors import PdfReadError

from revenue.money import aud_cents
from revenue.operational_visibility import RevenueOperationalVisibility
from revenue.repository import new_uid
from revenue.school_commencement import can_confirm_coe
from revenue.school_commission_history import reference_key
from revenue.services import RevenueService
from revenue.storage_locations import resolve_location
from revenue.secure_storage import configured_write_root, read_reference
from revenue.uploads import parse_statement_csv, stage_revenue_upload

ROOT = "/revenue/master-agent?kokos=1"
ENTITY = "entity-master-agent-kokos"
REGISTERED = "kokos_subject_registered"
CONTRACT = "kokos_contract_draft_saved"
SHARE = "kokos_share_review_saved"
STATEMENT = "kokos_statement_preview_saved"
MATCH = "kokos_statement_match_reviewed"
CONTRACT_DOC = "kokos_contract_draft"
STATEMENT_DOC = "kokos_statement_preview"
DOCUMENT_KINDS = (CONTRACT_DOC, STATEMENT_DOC)
EVENT_KIND = "kokos_intake"


def href(**params):
    return ROOT + ("&" + urlencode(params) if params else "")


def _required(form, key, label, maximum=200):
    value = str(form.get(key) or "").strip()
    if not value or len(value) > maximum:
        raise ValueError(f"请填写有效的{label}。")
    return value


def _date(value):
    try:
        day = date.fromisoformat(value)
    except ValueError:
        raise ValueError("请填写有效的结算期间。") from None
    if day.isoformat() != value:
        raise ValueError("结算日期必须使用 YYYY-MM-DD。")
    return day


class KokosIntake:
    def __init__(self, repo, actor, legacy_root):
        if not can_confirm_coe(repo.connection, actor):
            raise PermissionError("仅 sonnyz 可以操作 KOKOS。")
        self.repo, self.db, self.actor = repo, repo.connection, actor
        self.legacy_root = legacy_root
        self.service = RevenueService(repo)

    def _records(self, action):
        rows = self.db.execute(
            """SELECT after_json FROM revenue_audit_events
                WHERE aggregate_type=? AND action=? ORDER BY id DESC""",
            (EVENT_KIND, action),
        )
        results={}
        for row in rows:
            event=json.loads(row[0])
            results.setdefault(event["uid"],event)
        return list(results.values())

    def _command(self, action, form, payload, operation):
        token = _required(form, "idempotency_key", "提交编号", 160)
        with self.repo.fee_write_transaction():
            if not can_confirm_coe(self.db, self.actor):
                raise PermissionError("仅 sonnyz 可以操作 KOKOS。")
            return self.repo.command(
                idempotency_key=f"{action}:{token}", command_type=action,
                aggregate_type=EVENT_KIND, payload=payload, actor_user_id=self.actor,
                operation=operation,
            )

    def entity(self):
        registrations = self._records(REGISTERED)
        if not registrations:
            return None
        return self.repo.require_by_uid("revenue_entities", registrations[0]["uid"])

    def register(self, form):
        subject = "KOKOS International Melbourne"
        def operation():
            if current := self.entity():
                return current
            if self.db.execute("""SELECT 1 FROM revenue_entities WHERE uid=? OR
                (entity_type='master_agent' AND lower(trim(legal_name))=lower(?))""", (ENTITY,subject)).fetchone():
                raise ValueError("已有同名或同编号主体，请先核对资料。")
            self.db.execute(
                """INSERT INTO revenue_entities(uid,entity_type,legal_name,trading_name,currency_code,status,
                                               created_by,created_at)
                    VALUES(?,'master_agent',?,'KOKOS','AUD','inactive',?,?)""",
                (ENTITY, subject, self.actor, self.repo.now()),
            )
            return self.repo.require_by_uid("revenue_entities", ENTITY)
        return self._command(REGISTERED, form, {"subject":subject}, operation)

    def _require_entity(self):
        entity = self.entity()
        if not entity:
            raise ValueError("请先登记 KOKOS 主体。")
        return entity

    def _file(self, upload, kind, suffix, token):
        staged = stage_revenue_upload(configured_write_root(self.legacy_root) / "kokos-intake", upload, {suffix})
        document = self.service.register_document(
            kind, str(staged.path), staged.sha256, staged.mime_type, staged.size_bytes,
            "upload", self.actor, token,
        )
        return {"document_uid":document["uid"], "filename":staged.original_filename, "sha256":staged.sha256}

    def save_contract(self, form, upload):
        payload = upload.data
        if len(payload) > 20 * 1024 * 1024:
            raise ValueError("合同 PDF 超过大小限制。")
        try:
            pdf = PdfReader(BytesIO(payload))
            pages = len(pdf.pages) if not pdf.is_encrypted else 0
        except (PdfReadError, ValueError, OSError):
            raise ValueError("请上传可读取的合同 PDF。") from None
        if not pages:
            raise ValueError("请上传可读取的合同 PDF。")
        fingerprint = sha256(payload).hexdigest()
        def operation():
            entity = self._require_entity()
            for record in self._records(CONTRACT):
                if record["sha256"] == fingerprint:
                    return record
            file = self._file(upload, CONTRACT_DOC, ".pdf", f"kokos-contract:{fingerprint}")
            return {"uid":new_uid("kokos-contract"), "entity_uid":entity["uid"], **file,
                    "state":"pending_signature_and_effective_date","pages":pages}
        return self._command(CONTRACT, form, {"sha256":fingerprint}, operation)

    def review_share(self, form):
        if form.get("reviewed") != "1":
            raise ValueError("请先核对合同分成条款。")
        contract_uid = _required(form,"contract_uid","合同草稿")
        raw = _required(form,"year","分成年度",4)
        if len(raw)!=4 or not raw.isascii() or not raw.isdigit() or not 1900 <= int(raw) <= 9998:
            raise ValueError("请输入有效的四位分成年度。")
        share = aud_cents(_required(form,"aaie_share","AAIE 分成比例",8))
        if not 0 < share <= 10000:
            raise ValueError("AAIE 分成比例须大于 0 且不超过 100%。")
        reference = _required(form,"reference","条款出处",600)
        proposal = {"contract_uid":contract_uid,"year":int(raw),"aaie_basis_points":share,
                    "kokos_basis_points":10000-share,"reference":reference}
        def operation():
            contract = self._records(CONTRACT)
            if not contract or contract[0]["uid"] != contract_uid:
                raise ValueError("合同草稿已更新，请按最新原件核对。")
            return {"uid":new_uid("kokos-share"), **proposal, "state":"reviewed_draft"}
        return self._command(SHARE, form, proposal, operation)

    def save_preview(self, form, upload):
        reference = _required(form,"statement_reference","结算单号",100)
        key = reference_key(reference)
        if not key:
            raise ValueError("请输入可用于查重的结算单号。")
        start = _date(_required(form,"period_start","结算起日",10))
        end = _date(_required(form,"period_end","结算止日",10))
        if start>end:
            raise ValueError("结算起日不得晚于止日。")
        payload = upload.data
        if len(payload) > 10*1024*1024 or b"\x00" in payload:
            raise ValueError("结算单文件无效或超过大小限制。")
        rows = parse_statement_csv(payload, include_provider=True)
        if any(row["gross_commission_cents"] > 99999999999 for row in rows):
            raise ValueError("结算单金额超出可核对范围。")
        refs = [reference_key(row["external_reference"]) for row in rows if row["external_reference"]]
        if len(refs) != len(set(refs)) or any(not ref for ref in refs):
            raise ValueError("结算单行参考号重复或无效。")
        fingerprint = sha256(payload).hexdigest()
        request = {"sha256":fingerprint,"reference":reference,"reference_key":key,
                   "period_start":start.isoformat(),"period_end":end.isoformat()}
        def operation():
            entity = self._require_entity()
            for previous in self._records(STATEMENT):
                if previous["reference_key"]==key or previous["sha256"]==fingerprint:
                    if all(previous[field]==request[field] for field in request if field!="reference"):
                        return previous
                    raise ValueError("结算单号或原文件已存在，请先核对原预览。")
            contracts=self._records(CONTRACT)
            latest=contracts[0] if contracts else None
            share=next((review for review in self._records(SHARE)
                        if latest and review["contract_uid"]==latest["uid"] and review["year"]==start.year==end.year),
                       None)
            # The original settlement can be previewed before the contract and
            # student are confirmed. The claim amount is resolved after matching.
            preview = [{**row,"line":i,"aaie_cents":None} for i,row in enumerate(rows,1)]
            file=self._file(upload,STATEMENT_DOC,".csv",f"kokos-statement:{fingerprint}")
            return {"uid":new_uid("kokos-preview"),"entity_uid":entity["uid"],**request,**file,
                    "currency":"AUD","share_review":share,"rows":preview,"state":"preview"}
        return self._command(STATEMENT,form,request,operation)

    def _preview(self, uid):
        return next((item for item in self._records(STATEMENT) if item["uid"]==uid),None)

    def candidates(self, student):
        if not student or len(student)>32 or not RevenueOperationalVisibility(self.db).is_student_visible(student):
            return []
        rows=self.db.execute(
            """SELECT e.uid component_uid,c.uid case_uid,c.application_cycle_id,p.student_id,
                      trim(p.passport_first_name || ' ' || p.passport_last_name) student_name,
                      ap.submission_channel, ap.master_agent_id,
                      coalesce(ps.provider_name,pa.provider_name,sch.school_name,se.school_name_snapshot) institution,
                      coalesce(seg.course_name,ap.course_name,sc.course_name,se.course_name_snapshot) course
               FROM revenue_enrolment_components e JOIN revenue_commercial_cases c ON c.id=e.commercial_case_id
               JOIN students p ON p.student_id=c.student_id
               LEFT JOIN higher_education_package_segments seg ON seg.id=e.higher_education_package_segment_id
               LEFT JOIN higher_education_applications ap ON ap.id=coalesce(seg.application_id,e.higher_education_application_id)
                   AND ap.application_cycle_id=c.application_cycle_id
               LEFT JOIN higher_education_providers ps ON ps.id=seg.teaching_provider_id
               LEFT JOIN higher_education_providers pa ON pa.id=ap.provider_id
               LEFT JOIN revenue_school_courses sc ON sc.enrolment_component_id=e.id
                   AND sc.commercial_case_id=c.id AND sc.status='active'
               LEFT JOIN student_school_enrolments se ON se.id=e.school_enrolment_id AND se.student_id=c.student_id
               LEFT JOIN cycle_final_acceptances fa ON fa.id=e.final_acceptance_id AND fa.student_id=c.student_id
               LEFT JOIN schools sch ON sch.id=coalesce(sc.school_id,se.school_id,fa.school_id)
               WHERE c.student_id=? AND e.status='active'
                 AND (ap.id IS NULL OR (ap.is_current=1 AND ap.status NOT IN ('Withdrawn','Superseded')))
               ORDER BY e.id""",(student,),
        )
        return [dict(row) for row in rows if row["institution"] and row["course"]]

    def review_match(self, form):
        uid = _required(form,"preview_uid","结算单预览")
        line = _required(form,"line","结算单行",4)
        if not line.isascii() or not line.isdigit():
            raise ValueError("结算单行号无效。")
        line=int(line)
        note=_required(form,"note","人工核对依据",600)
        if form.get("reviewed")!="1":
            raise ValueError("请对照结算单和 CRM 疑似归属，确认后再保存。")
        decision=form.get("decision")
        if decision not in {"match", "unmatch"}:
            raise ValueError("请选择有效的匹配操作。")
        clear=decision=="unmatch"
        student="" if clear else _required(form,"student","学生编号",32)
        component="" if clear else _required(form,"component_uid","CRM 课程")
        revision=str(form.get("revision") or "")
        request={"preview_uid":uid,"line":line,"student":student,"component_uid":component,
                 "previous_revision":revision,"note":note}
        def operation():
            preview=self._preview(uid)
            if not preview or not 1<=line<=len(preview["rows"]):
                raise LookupError("找不到待核对的结算单行。")
            latest=self._matches(uid)
            previous=latest.get(line)
            if revision!=(previous or {}).get("uid",""):
                raise ValueError("本行已被核对，请刷新后再操作。")
            target=None
            if not clear:
                target=next((item for item in self.candidates(student) if item["component_uid"]==component),None)
                if not target:
                    raise ValueError("该课程与所选学生不匹配，或记录已失效。")
                if target["submission_channel"] == "Direct":
                    raise ValueError("CRM 将此课程标为直接申请，请先核实代理归属。")
                entity = self._require_entity()
                if target["master_agent_id"] is not None and target["master_agent_id"] != entity["id"]:
                    raise ValueError("CRM 将此课程关联到另一家代理，请先核实实际递交。")
                if any(number!=line and match["target"] and match["target"]["component_uid"]==component
                       for number,match in latest.items()):
                    raise ValueError("该课程已用于同一份结算单的另一行，请先核对是否重复。")
            elif not previous or not previous["target"]:
                raise ValueError("本行尚未匹配。")
            estimate = self._matched_claim_preview(preview, line, target) if target else None
            return {"uid":new_uid("kokos-match"),**request,"target":target,"claim_preview":estimate}
        return self._command(MATCH,form,request,operation)

    def _matched_claim_preview(self, preview, line, target):
        from revenue.master_agent_contracts import preview_claim
        from revenue.offer_agent_routing import offer_claim_basis, records_for_student

        approved = [r for r in records_for_student(self.db,target["student_id"]).values()
                    if r["verified"] and r["channel"]==ENTITY and r["cycle_id"]==target["application_cycle_id"]
                    and r["institution"].strip().casefold()==target["institution"].strip().casefold()
                    and r["course"].strip().casefold()==target["course"].strip().casefold()]
        if len(approved)!=1:
            return None
        paid = preview["rows"][line-1]["gross_commission_cents"]
        offer = approved[0]["offer_id"]
        start = offer_claim_basis(self.db,offer,target["student_id"],preview["period_start"])
        end = offer_claim_basis(self.db,offer,target["student_id"],preview["period_end"])
        if not start or start!=end or start["basis"]!="agent_received" or paid<=0:
            return None
        return {"contract_uid":start["uid"],"offer_id":offer,"basis":start["basis"],
                "aaie_cents":preview_claim(start,"agent_received",paid)}

    def _matches(self, uid):
        results={}
        for row in self._records(MATCH):
            if row["preview_uid"]==uid:
                results.setdefault(row["line"],row)
        return results

    def data(self, uid="", student=""):
        contracts=self._records(CONTRACT)
        previews=self._records(STATEMENT)
        selected=next((item for item in previews if item["uid"]==uid),None)
        return {"entity":self.entity(),"contracts":contracts,"latest":contracts[0] if contracts else None,
                "reviews":self._records(SHARE),"previews":previews,"selected":selected,
                "matches":self._matches(uid) if selected else {},
                "options":self.candidates(student) if selected else [],"student":student}

    def download(self, uid):
        document=self.repo.get_by_uid("revenue_documents",uid)
        if not document or document["document_kind"] not in DOCUMENT_KINDS:
            raise LookupError("找不到 KOKOS 文件。")
        registered=self.db.execute(
            """SELECT 1 FROM revenue_audit_events WHERE aggregate_type=? AND action IN (?,?)
                AND json_extract(after_json,'$.document_uid')=?""",(EVENT_KIND,CONTRACT,STATEMENT,uid),
        ).fetchone()
        if not registered:
            raise LookupError("找不到 KOKOS 文件。")
        def reader(sql,params=()):
            return list(self.db.execute(sql,params))
        home=configured_write_root(self.legacy_root)
        data=read_reference(self.legacy_root,resolve_location(document,reader),document["sha256"],
                            document["size_bytes"],secure_root=home)
        return data,document["mime_type"]
