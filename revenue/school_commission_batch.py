"""Review bank and remittance originals before recording school commission receipts."""

import csv
from io import StringIO
import json
from pathlib import Path

from revenue.money import aud_cents
from revenue.repository import new_uid
from revenue.school_commencement import can_confirm_coe
from revenue.school_commission_history import reference_key
from revenue.school_commission_settlement import (
    BANK, SchoolCommissionSettlement, _cents, _day, _key, _text, check_bank_duplicate,
)
from revenue.services import RevenueService

ROOT = "/revenue/school-commission-batch"
IMPORT = "school_commission_batch_imported"
MATCH = "school_commission_batch_match_confirmed"
POST = "school_commission_batch_receipt_posted"
DOCUMENT = "school_commission_batch_source"
BANK_COLUMNS = ("account", "transaction_id", "date", "amount", "currency", "payer")
REMIT_COLUMNS = ("account", "transaction_id", "payer", "kind", "number",
                 "student_id", "component_uid", "period", "amount", "currency")
MAX_BYTES = 512 * 1024
MAX_ROWS = 200


def parse_csv(data, columns):
    if not data or len(data) > MAX_BYTES:
        raise ValueError("CSV 不能为空或超过 512 KB。")
    try:
        source = csv.DictReader(StringIO(data.decode("utf-8-sig"), newline=""), strict=True)
        if tuple(source.fieldnames or ()) != columns:
            raise ValueError("CSV 表头与模板不符。")
        rows = []
        for index, raw in enumerate(source, 2):
            if index > MAX_ROWS + 1:
                raise ValueError("每份 CSV 最多 200 条记录。")
            if None in raw or any(v is None or len(v) > 200 or any(ord(c) < 32 for c in v)
                                  for v in raw.values()):
                raise ValueError(f"CSV 第 {source.line_num} 行的字段无效。")
            rows.append({"line": source.line_num, **{k: v.strip() for k, v in raw.items()}})
    except (UnicodeError, csv.Error) as exc:
        raise ValueError("请上传格式完整的 UTF-8 CSV。") from exc
    if not rows:
        raise ValueError("CSV 没有明细。")
    return rows


def bank_identity(row):
    return reference_key(row["account"]), reference_key(row["transaction_id"])


def _payer(value):
    return " ".join(value.split()).casefold()


def _positive(value):
    try:
        return _cents(aud_cents(value))
    except ValueError as exc:
        raise ValueError("仅支持正数 AUD 入款，负数和退款请单独核对。") from exc


class SchoolCommissionBatch:
    def __init__(self, repo, actor, simulation):
        self.repo, self.db, self.actor = repo, repo.connection, actor
        self.simulation = int(bool(simulation))
        if not can_confirm_coe(self.db, actor):
            raise PermissionError("仅 sonnyz 可访问学校佣金批量对账。")

    def _events(self, actions, uid=None):
        # Action names come from this module. All source data uses bound parameters.
        marks = ",".join("?" for _ in actions)
        return self.db.execute(
            f"""SELECT action,after_json,actor_user_id,occurred_at FROM revenue_audit_events
                WHERE action IN ({marks}) AND json_extract(after_json,'$.simulation')=?
                  AND (? IS NULL OR aggregate_uid=?) ORDER BY id DESC""",
            (*actions, self.simulation, uid, uid),
        )

    def _command(self, action, data, key, operation):
        with self.repo.fee_write_transaction():
            return self.repo.command(
                idempotency_key=f"{action}:{_text(key, '提交编号', 150)}",
                command_type=action, aggregate_type="school_commission_batch",
                payload={"simulation": self.simulation, **data}, actor_user_id=self.actor,
                operation=operation,
            )

    def imports(self):
        for event in self._events((IMPORT,)):
            batch = json.loads(event["after_json"])
            yield {"uid": batch["uid"], "filename": batch["filename"],
                   "count": len(batch["bank"]), "at": event["occurred_at"]}

    def source(self, uid):
        event = self._events((IMPORT,), uid).fetchone()
        if not event:
            raise LookupError("找不到批量对账记录。")
        return json.loads(event["after_json"])

    def document(self, uid, category):
        key = {"bank": "bank_doc", "remittance": "remit_doc", "attachment": "attachment_doc"}.get(category)
        source = self.source(uid)
        if not key or not source.get(key):
            raise LookupError("找不到该原件。")
        return self.repo.require_by_uid("revenue_documents", source[key])

    def upload(self, bank_upload, remit_upload, attachment, store):
        from revenue.uploads import stage_revenue_upload

        bank = parse_csv(bank_upload.data, BANK_COLUMNS)
        remittance = parse_csv(remit_upload.data, REMIT_COLUMNS) if remit_upload else []
        supplied = (
            ("bank_doc", bank_upload, {".csv"}, MAX_BYTES),
            ("remit_doc", remit_upload, {".csv"}, MAX_BYTES),
            ("attachment_doc", attachment, {".pdf"}, 5 * 1024 * 1024),
        )
        staged = {kind: stage_revenue_upload(None, file, extensions, max_bytes=limit, encrypted_store=store)
                  for kind, file, extensions, limit in supplied if file is not None}
        digests = {kind: proof.sha256 for kind, proof in staged.items()}
        uid = "school-batch-" + _key((self.simulation, digests))[:40]

        def operation():
            finance = RevenueService(self.repo)
            documents = {kind: finance.register_document(
                DOCUMENT, str(proof.path), proof.sha256, proof.mime_type, proof.size_bytes,
                "upload", self.actor, "school-batch-source:" + _key(str(proof.path)),
            )["uid"] for kind, proof in staged.items()}
            return {"uid": uid, "simulation": self.simulation, "filename": staged["bank_doc"].original_filename,
                    "bank": bank, "remittance": remittance, **documents}

        # Identical originals resolve to the same batch even when the upload is repeated.
        return self._command(IMPORT, {"uid": uid}, uid, operation)

    def _invoice_service(self, number):
        # Resolve the currently effective invoice number, including an approved reissue.
        from revenue.school_invoice_corrections import POSTED, active_issued, adjustments

        ids = {r[0] for r in self.db.execute(
            """SELECT uid FROM revenue_invoices WHERE invoice_number=? COLLATE NOCASE
               AND status='issued' AND document_kind='direct_commission_invoice'""", (number,))}
        ids.update(r[0] for r in self.db.execute(
            """SELECT json_extract(after_json,'$.invoice') FROM revenue_audit_events
               WHERE action=? AND json_extract(after_json,'$.number')=? COLLATE NOCASE
                 AND json_extract(after_json,'$.mode') IN ('replace','increase')""", (POSTED, number)))
        matches = []
        for uid in sorted(ids):
            try:
                service = SchoolCommissionSettlement(self.repo, self.actor, self.simulation, "invoice", uid)
            except LookupError:
                continue
            current = active_issued(adjustments(self.db, uid))
            effective = current["number"] if current else service.reference()
            if effective.casefold() == number.casefold():
                matches.append(service)
        if len(matches) != 1:
            raise ValueError("发票号无法唯一匹配当前有效的已签发发票。")
        return matches[0]

    def _vic_service(self, number):
        matches = self.db.execute(
            """SELECT uid FROM revenue_vic_rcti
               WHERE simulation=? AND json_extract(review_json,'$.header.number')=? COLLATE NOCASE""",
            (self.simulation, number),
        ).fetchall()
        if len(matches) != 1:
            raise ValueError("维州 RCTI 编号无法唯一确认。")
        return SchoolCommissionSettlement(self.repo, self.actor, self.simulation, "vic", matches[0][0])

    def _resolve(self, bank, details):
        current = None
        lines = {}
        targets = set()
        for detail in details:
            if detail["currency"] != "AUD" or not detail["number"] or not detail["payer"]:
                raise ValueError("结算明细须填付款主体、单号及 AUD 币种。")
            amount = _positive(detail["amount"])
            voucher = detail["number"]
            if detail["kind"] == "invoice":
                service = self._invoice_service(voucher)
                candidates = service.selected_lines()
                if any(detail[k] for k in ("student_id", "component_uid", "period")):
                    raise ValueError("发票结算行请留空维州学生和期次字段。")
                selector = service.target_uid
            elif detail["kind"] == "vic":
                service = self._vic_service(voucher)
                candidates = [line for line in service.selected_lines()
                              if detail["student_id"] and detail["component_uid"] and detail["period"]
                              and (detail["student_id"], detail["component_uid"], detail["period"]) ==
                              (line["source_student_id"], line["component_uid"], line["period"])]
                selector = candidates[0]["uid"] if len(candidates) == 1 else None
                if not selector:
                    raise ValueError("维州 RCTI 缺少已确认的学生、课程或期次对应。")
            else:
                raise ValueError("结算类型须为 invoice 或 vic。")
            name = _payer(service.name)
            if _payer(detail["payer"]) != name or (bank["payer"] and _payer(bank["payer"]) != name):
                raise ValueError("银行流水、结算单和系统付款主体不一致。")
            if current and current.scope != service.scope:
                raise ValueError("同一笔银行流水只能确认至同一付款主体的发票或同一张维州 RCTI。")
            current = current or service
            if selector in targets:
                raise ValueError("结算单重复列出同一发票或 RCTI 学生期次。")
            targets.add(selector)
            available = [line for line in candidates if line["balance"] > 0]
            balance = sum(line["balance"] for line in available)
            if not balance:
                raise ValueError("单据没有可分配的未收余额。")
            if len(available) > 1 and amount < balance:
                raise ValueError("该发票含多条未收明细，部分付款须通过现有逐笔分配入口核对。")
            for line in available:
                assigned = min(amount, line["balance"])
                lines[line["uid"]] = {"uid": line["uid"], "description": line["description"],
                                      "number": line["number"], "amount": assigned,
                                      "balance": line["balance"], "remit_line": detail["line"],
                                      "delivery": line.get("delivery")}
                amount -= assigned
        return current, list(lines.values())

    def status(self, uid, only=None):
        source = self.source(uid)
        doc = self.document(uid, "bank")
        states = {}
        for event in self._events((MATCH, POST), uid):
            result = json.loads(event["after_json"])
            states.setdefault(result["line"], result)
        remittance = {}
        for row in source["remittance"]:
            remittance.setdefault(bank_identity(row), []).append(row)
        counts = {}
        for row in source["bank"]:
            identity = bank_identity(row)
            counts[identity] = counts.get(identity, 0) + 1
        free_remit = [row["line"] for ident, rows in remittance.items() if ident not in counts for row in rows]
        result = []
        for row in source["bank"]:
            line = row["line"]
            if only is not None and line != only:
                continue
            state = states.get(line)
            view = {"bank": row, "state": state, "issues": [], "lines": []}
            result.append(view)
            if state and state.get("receipt"):
                continue
            try:
                account, reference = bank_identity(row)
                if not account or not reference or len(account) > 100 or len(reference) > 100:
                    raise ValueError("缺少银行账户或稳定流水号，须核对原件。")
                if counts[(account, reference)] != 1:
                    raise ValueError("本批次重复列出同一银行账户和流水号。")
                if row["currency"] != "AUD":
                    raise ValueError("暂只支持 AUD 佣金到账。")
                day, amount = _day(row["date"]), _positive(row["amount"])
                view["amount"] = amount
                check_bank_duplicate(self.db, self.simulation, account, reference, doc["sha256"],
                                     batch_source=True)
                details = remittance.get((account, reference))
                if not details:
                    raise ValueError("缺少对应结算明细。")
                if sum(_positive(detail["amount"]) for detail in details) > amount:
                    raise ValueError("结算明细合计超过银行到账，请核对结算单。")
                service, lines = self._resolve(row, details)
                allocations = {entry["uid"]: entry["amount"] for entry in lines}
                if sum(allocations.values()) > amount:
                    raise ValueError("结算明细建议分配超过银行到账，请核对结算单。")
                service._check_allocations(allocations, day)
                view.update(lines=lines, remaining=amount-sum(allocations.values()),
                            short=sum(x["balance"]-x["amount"] for x in lines),
                            kind=service.kind, target=service.target_uid, payer=service.name)
                view["revision"] = _key((view["kind"], view["target"], lines))
            except (ValueError, LookupError) as exc:
                view["issues"].append(str(exc))
        return source, result, free_remit

    def confirm(self, uid, line, revision, key):
        def operation():
            _, rows, _ = self.status(uid, line)
            if not rows:
                raise LookupError("找不到该银行流水行。")
            row = rows[0]
            if row["issues"] or row.get("revision") != revision or not row["lines"]:
                raise ValueError("匹配建议已变更或缺少凭证，请刷新后核对。")
            if row["state"] and row["state"].get("receipt"):
                raise ValueError("该银行流水已入账。")
            return {"uid": uid, "line": line, "revision": revision, "simulation": self.simulation,
                    "match_uid": new_uid("school-bank-match"), "kind": row["kind"], "target": row["target"],
                    "confirmed_at": self.repo.now(), "lines": row["lines"],
                    "remaining": row["remaining"], "short": row["short"]}

        return self._command(MATCH, {"uid": uid, "line": line, "revision": revision}, key, operation)

    def post(self, uid, line, match_uid, key, store):
        def operation():
            _, rows, _ = self.status(uid, line)
            if not rows:
                raise LookupError("找不到该银行流水行。")
            row = rows[0]
            state = row["state"] or {}
            if state.get("match_uid") != match_uid or state.get("receipt"):
                raise ValueError("请先确认该笔匹配，或查看已入账记录。")
            if row["issues"] or row.get("revision") != state["revision"] or not row["lines"]:
                raise ValueError("确认后的余额或凭证已变更，请重新核对匹配。")
            bank_document = self.document(uid, "bank")
            remittance = self.document(uid, "remittance")
            for original in (bank_document, remittance):
                store.read(Path(original["storage_path"]), original["sha256"], original["size_bytes"])
            bank = row["bank"]
            service = SchoolCommissionSettlement(self.repo, self.actor, self.simulation, state["kind"], state["target"])
            posted = service.receive_batch(
                row["amount"], bank["date"], *bank_identity(bank), bank_document,
                {entry["uid"]: entry["amount"] for entry in row["lines"]},
                f"{uid}:{line}:{match_uid}", source_line=line,
            )
            return {**state, "receipt": posted["uid"], "posted_at": self.repo.now()}

        return self._command(POST, {"uid": uid, "line": line, "match_uid": match_uid}, key, operation)
