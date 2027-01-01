"""Master Agent directory, signed contract versions and data for future claims."""

from datetime import date
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path

from pypdf import PdfReader
from pypdf.errors import PdfReadError

from revenue.kokos_intake import CONTRACT, ENTITY, _required
from revenue.money import apply_basis_points, aud_cents
from revenue.repository import new_uid
from revenue.uploads import stage_revenue_upload

DOCUMENT = "master_agent_contract_private"
DRAFT = "master_agent_contract_draft_saved"
ACTIVATE = "master_agent_contract_activated"
REGISTER = "master_agent_subject_registered"
BASES = {
    "agent_received": "代理实际收到的院校佣金",
    "tuition_paid": "实际已付学费",
    "tuition_payable": "合同认可的应付学费",
    "other": "合同另有约定",
}
OFFICE_OPTIONS = {"": "不区分办公室", "melbourne": "Melbourne", "guangzhou": "Guangzhou",
                  "both": "Melbourne 及 Guangzhou（合同均覆盖）"}


def iso_date(value, field):
    try:
        parsed = date.fromisoformat(value)
    except (TypeError, ValueError):
        raise ValueError(f"请填写有效的{field}。") from None
    if parsed.isoformat() != value:
        raise ValueError(f"请按 YYYY-MM-DD 填写{field}。")
    return value


def agent_directory(db):
    return [dict(row) for row in db.execute(
        "SELECT uid,legal_name FROM revenue_entities WHERE entity_type='master_agent' ORDER BY legal_name, id"
    )]


def _label(value):
    return " ".join(value.strip().casefold().split())


def _pdf(upload, store):
    data = upload.data
    if len(data) > 20 * 1024 * 1024:
        raise ValueError("合同 PDF 不能超过 20 MB。")
    try:
        reader = PdfReader(BytesIO(data))
        if reader.is_encrypted or not len(reader.pages):
            raise ValueError()
    except (PdfReadError, OSError, ValueError) as error:
        raise ValueError("请上传可读取的合同 PDF。") from error
    return stage_revenue_upload(None, upload, {".pdf"}, encrypted_store=store)


def _match_scope(rule, provider, course, office):
    return (not rule["provider"] or _label(rule["provider"]) == _label(provider)) and (
        not rule["course"] or _label(rule["course"]) == _label(course)) and (
        not rule["office"] or office in ("melbourne", "guangzhou") and rule["office"] in (office, "both"))


def _overlap(left, right):
    dates = left["effective_from"] <= right["effective_to"] and right["effective_from"] <= left["effective_to"]
    scope = all(not left[key] or not right[key] or _label(left[key]) == _label(right[key])
                for key in ("provider", "course"))
    office = not left["office"] or not right["office"] or "both" in {left["office"], right["office"]} or (
        left["office"] == right["office"])
    return dates and scope and office


def active_terms(db, agent_uid):
    return [json.loads(row[0]) for row in db.execute(
        """SELECT a.after_json FROM revenue_audit_events a
             JOIN revenue_contract_versions v ON v.uid=a.aggregate_uid AND v.status='active'
             JOIN revenue_contract_groups g ON g.id=v.contract_group_id AND g.contract_kind='master_agent'
             JOIN revenue_entities e ON e.id=g.revenue_entity_id AND e.status='active'
            WHERE a.action=? AND e.uid=? ORDER BY a.id DESC""", (ACTIVATE, agent_uid),
    )]


def claim_basis(db, agent_uid, on, provider, course, office):
    """Resolve the only signed version covering the confirmed routing and date."""
    iso_date(on, "合同适用日期")
    matches = [rule for rule in active_terms(db, agent_uid)
               if rule["effective_from"] <= on <= rule["effective_to"] and _match_scope(rule, provider, course, office)]
    return matches[0] if len(matches) == 1 else None


def preview_claim(rule, verified_basis, amount_cents):
    if not rule or rule["basis"] != verified_basis or type(amount_cents) is not int or amount_cents <= 0:
        raise ValueError("请先核对有效合同及合同认可的实际计佣金额。")
    return apply_basis_points(amount_cents, rule["rate_basis_points"])


class MasterAgentContracts:
    def __init__(self, workspace):
        self.workspace = workspace
        self.db = workspace.db

    def register(self, form):
        name = _required(form, "agent_name", "Master Agent 名称", 180)
        if _label(name) in {"kokos", "kokos international melbourne"}:
            return self.workspace.register(form)
        def operation():
            if any(_label(row["legal_name"]) == _label(name) for row in agent_directory(self.db)):
                raise ValueError("该名称已有 Master Agent，请在原主体上登记合同。")
            uid = new_uid("entity-master-agent")
            self.db.execute(
                """INSERT INTO revenue_entities(uid,entity_type,legal_name,currency_code,status,created_by,created_at)
                   VALUES(?,'master_agent',?,'AUD','inactive',?,?)""",
                (uid, name, self.workspace.actor, self.workspace.repo.now()),
            )
            return self.workspace.repo.require_by_uid("revenue_entities", uid)
        return self.workspace._command(REGISTER, form, {"name": name}, operation)

    def _document(self, proof, purpose):
        service = self.workspace.service
        existing = self.db.execute("""SELECT uid FROM revenue_documents
            WHERE document_kind=? AND storage_path=? AND sha256=?""", (DOCUMENT, str(proof.path), proof.sha256)).fetchone()
        if existing:
            return self.workspace.repo.require_by_uid("revenue_documents", existing[0])
        token = sha256(str(proof.path).encode()).hexdigest()
        return service.register_document(DOCUMENT, str(proof.path), proof.sha256, proof.mime_type,
                                         proof.size_bytes, purpose, self.workspace.actor, f"master-agent-source:{token}")

    def save_draft(self, form, upload, store):
        agent = _required(form, "agent_uid", "Master Agent", 100)
        start = iso_date(form.get("effective_from"), "生效日期")
        end = iso_date(form.get("effective_to"), "失效日期")
        if end < start:
            raise ValueError("失效日期不得早于生效日期。")
        rate = aud_cents(form.get("rate"))
        if not 0 < rate <= 10000:
            raise ValueError("佣金比例须大于 0% 且不超过 100%。")
        basis = form.get("basis")
        if basis not in BASES:
            raise ValueError("请选择合同认可的计佣基数。")
        basis_note = _required(form, "basis_note", "条款出处和计佣基数说明", 600)
        office = str(form.get("office_scope") or "")
        if office not in OFFICE_OPTIONS or (agent == ENTITY and not office):
            raise ValueError("请填写合同明确覆盖的办公室。")
        provider, course, notes = (str(form.get(key) or "").strip() for key in ("provider", "course", "contract_notes"))
        if len(provider)>200 or len(course)>200 or len(notes)>600 or (course and not provider):
            raise ValueError("如填写课程范围，须同时填写院校。请核对合同范围及备注。")
        proof = _pdf(upload, store)
        request = {"agent_uid":agent, "effective_from":start, "effective_to":end, "basis":basis,
                   "rate_basis_points":rate,"basis_note":basis_note,"office":office,"provider":provider,
                   "course":course,"notes":notes,"sha256":proof.sha256}

        def operation():
            entity = self.workspace.repo.require_by_uid("revenue_entities", agent)
            if entity["entity_type"] != "master_agent":
                raise ValueError("请选择有效的 Master Agent 主体。")
            for old in self.workspace._records(DRAFT):
                if old["agent_uid"] == agent and old["sha256"] == proof.sha256:
                    if any(old[key] != value for key,value in request.items()):
                        raise ValueError("同一合同原件已登记，请核对原版本。")
                    return old
            document = self._document(proof, "upload")
            used = self.db.execute("SELECT 1 FROM revenue_contract_versions WHERE document_id=?", (document["id"],)).fetchone()
            if used:
                raise ValueError("这份原件已用于其他合同版本，请核对原件。")
            row = self.db.execute("""SELECT id FROM revenue_contract_groups
                WHERE revenue_entity_id=? AND contract_kind='master_agent' ORDER BY id LIMIT 1""", (entity["id"],)).fetchone()
            group = row[0] if row else self.db.execute(
                """INSERT INTO revenue_contract_groups(uid,revenue_entity_id,contract_kind,created_by,created_at)
                   VALUES(?,?,'master_agent',?,?) RETURNING id""",
                (new_uid("master-agent-contracts"), entity["id"], self.workspace.actor, self.workspace.repo.now()),
            ).fetchone()[0]
            number = self.db.execute("""SELECT coalesce(max(version_no),0)+1 FROM revenue_contract_versions
                 WHERE contract_group_id=?""",(group,)).fetchone()[0]
            uid = new_uid("master-agent-contract")
            self.db.execute(
                """INSERT INTO revenue_contract_versions(uid,contract_group_id,version_no,document_id,
                       effective_from,effective_to,status,created_at) VALUES(?,?,?,?,?,?,'draft',?)""",
                (uid, group, number, document["id"], start, end, self.workspace.repo.now()),
            )
            return {**request,"uid":uid,"version":number,"filename":proof.original_filename,"document_uid":document["uid"]}

        return self.workspace._command(DRAFT, form, request, operation)

    def activate(self, form, upload, store, *, agent_uid=""):
        uid = _required(form, "contract_uid", "合同版本", 100)
        if agent_uid and not any(item["uid"] == uid and item["agent_uid"] == agent_uid
                                 for item in self.workspace._records(DRAFT)):
            raise LookupError("找不到该代理合同草稿。")
        if form.get("both_signed") != "1" or form.get("dates_confirmed") != "1":
            raise ValueError("请确认双方签署以及生效、失效日期。")
        signed_on = iso_date(form.get("signed_on"), "签署日期")
        if signed_on > date.today().isoformat():
            raise ValueError("双方签署日期不能晚于今天。")
        proof = _pdf(upload, store)
        request = {"contract_uid":uid, "signed_on":signed_on, "signed_sha256":proof.sha256}

        def operation():
            draft = next((item for item in self.workspace._records(DRAFT) if item["uid"]==uid), None)
            if not draft:
                raise LookupError("找不到该代理合同草稿。")
            version = self.workspace.repo.require_by_uid("revenue_contract_versions",uid)
            if version["status"] != "draft":
                raise ValueError("该合同版本已处理，请查看历史。")
            if draft["agent_uid"] == ENTITY and (proof.sha256 == draft["sha256"] or any(
                row["sha256"]==proof.sha256 for row in self.workspace._records(CONTRACT)
            )):
                raise ValueError("KOKOS 待签署草稿不能用作双方签署凭证。")
            if signed_on > draft["effective_to"]:
                raise ValueError("签署日期晚于合同失效日，请核对。")
            if any(_overlap(draft,rule) for rule in active_terms(self.db,draft["agent_uid"])):
                raise ValueError("同一代理覆盖范围内已有日期重叠的生效合同，请先核对版本。")
            signed = self._document(proof, "upload")
            self.db.execute("""UPDATE revenue_contract_versions SET status='active',signed_at=?,activated_at=?,
                               activated_by=? WHERE id=? AND status='draft'""",
                            (signed_on,self.workspace.repo.now(),self.workspace.actor,version["id"]))
            self.db.execute("UPDATE revenue_entities SET status='active' WHERE uid=? AND entity_type='master_agent'",
                            (draft["agent_uid"],))
            return {**draft, **request, "signed_document_uid":signed["uid"]}
        return self.workspace._command(ACTIVATE, form, request, operation)

    def data(self, agent_uid=""):
        activated={record["uid"]:record for record in self.workspace._records(ACTIVATE)}
        return {"agents":agent_directory(self.db),
                "contracts":[{**item,"activation":activated.get(item["uid"])} for item in self.workspace._records(DRAFT)
                             if not agent_uid or item["agent_uid"] == agent_uid]}

    def download(self, uid, store, *, agent_uid=""):
        if not any(uid in (item["document_uid"],item.get("signed_document_uid"))
                   for action in (DRAFT,ACTIVATE) for item in self.workspace._records(action)
                   if not agent_uid or item["agent_uid"] == agent_uid):
            raise LookupError("找不到该代理合同原件。")
        doc = self.workspace.repo.require_by_uid("revenue_documents",uid)
        if doc["document_kind"] != DOCUMENT:
            raise LookupError("找不到该代理合同原件。")
        return store.read(Path(doc["storage_path"]),doc["sha256"],doc["size_bytes"])
