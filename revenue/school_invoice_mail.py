"""Transactional school invoice outbox and a file-only rehearsal mailbox."""

from email import policy
from email.message import EmailMessage
from email.utils import format_datetime
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
import hashlib
import json
from os.path import lexists
import sqlite3
from time import sleep

from revenue.invoice_templates import FORMAL_INVOICE_KIND
from revenue.repository import canonical_json, new_uid
from revenue.school_invoice_reminders import EMAIL, draft_reminder
from revenue.school_invoice_release import FINANCE_COPY_ADDRESS, SENDER, payer_copy_addresses, payer_mail_addresses, release_values
from revenue.secure_storage import StorageUnavailable, read_secure, write_immutable
from revenue.storage_locations import resolve_location
from revenue.data_invoice_storage import SUFFIX, read_invoice_pdf


SETTINGS = "school_invoice_test_mail_settings"
QUEUED = "school_invoice_test_mail_queued"
ATTEMPTED = "school_invoice_test_mail_attempted"
RETRY = "school_invoice_test_mail_retry"
ISSUE_ACTIONS = ("school_commission_invoice_issued", "authority_commission_invoice_issued",
                 "institution_commission_invoice_issued")


def mail_settings(connection, entity_id):
    row = connection.execute(
        """SELECT after_json FROM revenue_audit_events
           WHERE action=? AND aggregate_uid=? ORDER BY id DESC LIMIT 1""",
        (SETTINGS, str(entity_id)),
    ).fetchone()
    return json.loads(row[0]) if row else {"enabled": False, "recipient": "", "verified": False, "revision": ""}


def save_mail_settings(repository, entity_id, actor, key, recipient, enabled, verified, expected_revision, *, smtp_recipient=None, payer_routing=False, simulation=True, cc=None, bcc=None):
    recipient = str(recipient or "").strip()
    if recipient and payer_routing:
        recipient = ", ".join(payer_mail_addresses(recipient, simulation=simulation))
    elif recipient and (len(recipient) > 254 or not EMAIL.fullmatch(recipient)
                        or (recipient != smtp_recipient if smtp_recipient else
                            not recipient.casefold().endswith(".test"))):
        raise ValueError("收件地址不符合当前隔离发信配置。")
    if enabled and (not recipient or not verified):
        raise ValueError("请核对学校财务邮箱后再启用自动发送。")
    payload = dict(uid=str(entity_id), enabled=bool(enabled), recipient=recipient,
                   verified=bool(recipient and verified), expected_revision=expected_revision,
                   transport="smtp" if smtp_recipient else ("mock" if simulation else "production"))
    if payer_routing:
        payload["routing"] = "payer"
        previous = mail_settings(repository.connection, entity_id)
        preserve = previous.get("transport", "mock") == payload["transport"] and previous.get("routing") == "payer"
        copies = payer_copy_addresses(
            recipient, previous.get("cc", "") if cc is None and preserve else cc or "",
            previous.get("bcc", "") if bcc is None and preserve else bcc or "", simulation=simulation,
        ) if recipient else ([], [])
        for field, addresses in zip(("cc", "bcc"), copies):
            if addresses or field in previous:
                payload[field] = ", ".join(addresses)
    def operation():
        current = mail_settings(repository.connection, entity_id)
        if current["revision"] != expected_revision:
            raise ValueError("学校发信设置已变更，请刷新后核对。")
        unchanged = (all(current[field] == payload[field] for field in ("enabled", "recipient", "verified"))
                     and current.get("transport", "mock") == payload["transport"]
                     and current.get("routing") == payload.get("routing")
                     and all(current.get(field, "") == payload.get(field, "") for field in ("cc", "bcc")))
        return {**payload, "revision": current["revision"] if unchanged else new_uid("mail-settings")}

    return repository.command(
        idempotency_key=f"invoice-mail-settings:{key}" if key else "",
        command_type=SETTINGS, aggregate_type="school_invoice_mail_settings", payload=payload,
        actor_user_id=actor, operation=operation,
    )


def save_mail_release(repository, entity_id, actor, key, revision, stage, recipient, evidence,
                      approval, claims, simulation, *, available_claims=None):
    request = dict(uid=str(entity_id), expected_revision=revision, stage=stage, recipient=recipient,
                   evidence=evidence, approval=approval, claims=list(claims), simulation=simulation)

    def operation():
        current = mail_settings(repository.connection,entity_id)
        if current["revision"]!=revision:
            raise ValueError("邮件试点设置已变更，请刷新后核对。")
        values = release_values(current,stage,recipient,evidence,approval,claims,simulation)
        if stage=="first" and (available_claims is None or not set(claims)<=available_claims()):
            raise ValueError("请选择本校尚未开票的已审核申领。")
        connection = repository.connection
        if stage=="first" and connection.execute(
            """SELECT 1 FROM revenue_outbox_events WHERE event_type=?
                 AND last_error_code IN ('smtp_inflight','smtp_uncertain')
                 AND json_extract(payload_json,'$.entity_id')=?
                 AND json_extract(payload_json,'$.transport')=? LIMIT 1""",
            (QUEUED,entity_id,values["transport"]),
        ).fetchone():
            raise ValueError("上一封邮件仍在发送或待核对，请先核对该邮件。")
        quarantined = connection.execute(
            """UPDATE revenue_outbox_events SET last_error_code='settings_changed'
               WHERE event_type=? AND dispatched_at IS NULL
                 AND coalesce(last_error_code,'') NOT IN ('smtp_inflight','smtp_uncertain','settings_changed')
                 AND json_extract(payload_json,'$.entity_id')=?
                 AND (json_extract(payload_json,'$.transport')=?
                      OR (?='candidate' AND json_extract(payload_json,'$.transport')='smtp'))""",
            (QUEUED,entity_id,values["transport"],values["transport"]),
        ).rowcount
        return {"uid":str(entity_id), **values, "revision":new_uid("mail-release"), "quarantined":quarantined}

    return repository.command(
        idempotency_key=f"invoice-mail-release:{key}" if key else "", command_type=SETTINGS,
        aggregate_type="school_invoice_mail_settings", payload=request, actor_user_id=actor, operation=operation,
    )


def enqueue_mail(repository, invoice, document, entity_id, actor, *, release=None, claim_uids=(),
                 payer_routing=False, simulation=True, authority_draft=None, institution_draft=None):
    settings = mail_settings(repository.connection, entity_id)
    if not (settings["enabled"] and settings["verified"]):
        return
    mode = settings.get("transport","mock")
    if payer_routing:
        if settings.get("routing") != "payer" or mode != ("mock" if simulation else "production"):
            return
        payer = repository.connection.execute(
            "SELECT legal_name FROM revenue_entities WHERE id=? AND status='active'", (entity_id,),
        ).fetchone()
        if not payer or invoice["revenue_entity_id"] != entity_id:
            raise ValueError("发票与付款主体不一致。")
    elif settings.get("routing") == "payer":
        return
    elif release:
        if mode!=release or list(sorted(claim_uids))!=settings.get("claims"):
            return
    elif mode not in {"mock","smtp"}:
        return
    payload = dict(uid=invoice["uid"], entity_id=entity_id,
                   recipient=settings.get("delivery_recipient",settings["recipient"]),
                   settings_revision=settings["revision"], invoice_number=invoice["invoice_number"],
                   gross_cents=invoice["gross_cents"], actor=actor, document_uid=document["uid"],
                   transport=mode)
    if mode in {"mock", "production"}:
        payload["cc"] = FINANCE_COPY_ADDRESS
    if payer_routing:
        cc, bcc = payer_copy_addresses(payload["recipient"], settings.get("cc", ""), settings.get("bcc", ""),
                                       simulation=simulation)
        payload.update(routing="payer", payer_name=" ".join(payer[0].split()))
        payload["cc"] = ", ".join([FINANCE_COPY_ADDRESS, *cc])
        if bcc:
            payload["bcc"] = ", ".join(bcc)
        if authority_draft:
            payload["authority_draft"] = authority_draft
        if institution_draft:
            payload["institution_draft"] = institution_draft
    payload["message"] = _message_fields(payload, SENDER if mode != "mock" or payer_routing else None)
    payload["attachment_sha256"] = document["sha256"]
    if release:
        payload.update(finance_recipient=settings["recipient"], evidence=settings["evidence"],
                       approval=settings["approval"])
    repository.command(
        idempotency_key=f"invoice-mail:{invoice['uid']}", command_type=QUEUED,
        aggregate_type="invoice", payload=payload, actor_user_id=actor, operation=lambda: payload,
    )


def _act_initial_document(connection, uid, simulation):
    from revenue.act_invoice import INITIAL, INITIAL_DOCUMENT

    if not connection.execute(
        "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='revenue_authority_payers'"
    ).fetchone():
        return None
    return connection.execute(
        """SELECT d.*, p.revenue_entity_id, e.legal_name, a.after_json
             FROM revenue_documents d JOIN revenue_audit_events a
               ON a.action=? AND json_extract(a.after_json,'$.document_uid')=d.uid
               AND json_extract(a.after_json,'$.sha256')=d.sha256
             JOIN revenue_authority_payers p ON p.state_code='ACT'
             JOIN revenue_entities e ON e.id=p.revenue_entity_id AND e.status='active'
            WHERE d.uid=? AND d.document_kind=? AND json_extract(a.after_json,'$.simulation')=?
              AND json_extract(a.after_json,'$.payer_id')=p.revenue_entity_id""",
        (INITIAL, uid, INITIAL_DOCUMENT, int(simulation)),
    ).fetchone()


def preview_invoice_mail(connection, invoice_uid, simulation):
    """Preview a manually requested first send of an issued school invoice."""
    from revenue.school_invoice_corrections import has_adjustment

    if has_adjustment(connection, invoice_uid):
        raise ValueError("原票已有更正，请先核对最新单据，旧版邮件不可发送。")
    if mail_status(connection, invoice_uid):
        raise ValueError("这张发票已有邮件记录，请查看发送状态。")
    initial = _act_initial_document(connection, invoice_uid, simulation)
    invoice = connection.execute(
        """SELECT i.revenue_entity_id,i.invoice_number,i.gross_cents,d.uid AS document_uid,
                  d.sha256,e.legal_name,a.action,a.after_json
             FROM revenue_invoices i JOIN revenue_documents d ON d.id=i.document_id
             JOIN revenue_entities e ON e.id=i.revenue_entity_id
             JOIN revenue_audit_events a ON a.aggregate_uid=i.uid
            WHERE i.uid=? AND i.status='issued' AND d.document_kind=?
              AND a.action IN (?,?,?) AND json_extract(a.after_json,'$.simulation')=?
              AND (a.action<>? OR json_extract(a.after_json,'$.target[0]') IN ('school','provider'))
              AND json_extract(a.after_json,'$.document_uid')=d.uid
              AND (a.action=? OR json_extract(a.after_json,'$.sha256')=d.sha256)
            ORDER BY a.id DESC LIMIT 1""",
        (invoice_uid, FORMAL_INVOICE_KIND, *ISSUE_ACTIONS, int(simulation), ISSUE_ACTIONS[2], ISSUE_ACTIONS[0]),
    ).fetchone()
    if initial:
        archived = json.loads(initial["after_json"])
        invoice = {**dict(initial), "document_uid":initial["uid"],
                   "invoice_number":archived["number"], "gross_cents":archived["gross_cents"]}
    if not invoice:
        raise ValueError("请选择本环境已签发且原版附件可核对的学校佣金发票。")
    entity = invoice["revenue_entity_id"]
    settings = mail_settings(connection, entity)
    mode = "mock" if simulation else "production"
    if not (settings["verified"] and settings.get("routing") == "payer" and settings.get("transport") == mode):
        raise ValueError("请先核对付款主体的学校收票邮箱。")
    recipient = ", ".join(payer_mail_addresses(settings["recipient"], simulation=simulation))
    cc, bcc = payer_copy_addresses(recipient, settings.get("cc", ""), settings.get("bcc", ""),
                                   simulation=simulation)
    issuance = json.loads(invoice["after_json"])
    event = {
        "mail_kind": "manual_invoice", "uid": invoice_uid, "entity_id": entity,
        "invoice_number": invoice["invoice_number"], "gross_cents": invoice["gross_cents"],
        "payer_name": " ".join(invoice["legal_name"].split()), "recipient": recipient,
        "cc": ", ".join([FINANCE_COPY_ADDRESS, *cc]), "bcc": ", ".join(bcc),
        "settings_revision": settings["revision"], "routing": "payer", "transport": mode,
        "document_uid": invoice["document_uid"], "attachment_sha256": invoice["sha256"],
    }
    if initial:
        event["act_initial"] = True
    elif invoice["action"] == ISSUE_ACTIONS[2]:
        event["institution_draft"] = [issuance["contract_draft_uid"], issuance["draft_uid"]]
    elif invoice["action"] == ISSUE_ACTIONS[1]:
        link = connection.execute(
            """SELECT a.contract_draft_uid,a.draft_uid FROM revenue_authority_invoices a
                 JOIN revenue_invoices i ON i.id=a.invoice_id WHERE i.uid=? AND a.draft_uid=?""",
            (invoice_uid, issuance["draft_uid"]),
        ).fetchone()
        if not link:
            raise ValueError("请先核对教育局发票与合同草稿的关联。")
        event["authority_draft"] = list(link)
    event["message"] = _message_fields(event, SENDER)
    if not payer_invoice_approved(connection, event, simulation):
        raise ValueError("发票的付款主体或原版附件无法核对。")
    return {**event, "digest": hashlib.sha256(canonical_json(event).encode()).hexdigest()}


def queue_invoice_mail(repository, invoice_uid, actor, simulation, digest, key):
    if not key or not digest:
        raise ValueError("请先预览并确认发票邮件。")
    connection = repository.connection
    owns_transaction = not connection.in_transaction
    if owns_transaction:
        connection.execute("BEGIN IMMEDIATE")
    try:
        existing = mail_status(connection, invoice_uid)
        if existing:
            if (existing.get("mail_kind") != "manual_invoice" or existing.get("digest") != digest
                    or existing["transport"] != ("mock" if simulation else "production")):
                raise ValueError("这张发票已有邮件记录，请查看发送状态。")
            result = existing
        else:
            draft = preview_invoice_mail(connection, invoice_uid, simulation)
            if draft["digest"] != digest:
                raise ValueError("收票邮箱或发票资料已变更，请重新预览。")
            result = repository.command(
                idempotency_key=f"manual-invoice-mail:{invoice_uid}:{key}", command_type=QUEUED,
                aggregate_type="invoice", payload={"invoice_uid": invoice_uid, "digest": digest},
                actor_user_id=actor, operation=lambda: {**draft, "actor": actor},
            )
        if owns_transaction:
            connection.commit()
        return result
    except BaseException:
        if owns_transaction:
            connection.rollback()
        raise


def preview_reminder_mail(connection, invoice_uid, simulation):
    from revenue.school_invoice_corrections import has_adjustment

    if has_adjustment(connection, invoice_uid):
        raise ValueError("原票已有更正，请先核对最新单据，旧版邮件不可发送。")
    from revenue.toorak_settlement import settlement_summary

    invoice = connection.execute(
        """SELECT i.*,d.uid AS document_uid,d.sha256,e.legal_name,a.action,a.after_json
             FROM revenue_invoices i JOIN revenue_documents d ON d.id=i.document_id
             JOIN revenue_entities e ON e.id=i.revenue_entity_id
             JOIN revenue_audit_events a ON a.aggregate_uid=i.uid
            WHERE i.uid=? AND i.status='issued' AND d.document_kind=?
              AND a.action IN (?,?,?) AND json_extract(a.after_json,'$.simulation')=?
            ORDER BY a.id DESC LIMIT 1""",
        (invoice_uid, FORMAL_INVOICE_KIND, *ISSUE_ACTIONS, int(simulation)),
    ).fetchone()
    if not invoice:
        raise ValueError("请选择本环境已签发的佣金发票。")
    entity = invoice["revenue_entity_id"]
    settings = mail_settings(connection, entity)
    mode = "mock" if simulation else "production"
    if not (settings["verified"] and settings.get("routing") == "payer" and settings.get("transport") == mode):
        raise ValueError("请先核对付款主体的学校收票邮箱。")
    lines = [row[0] for row in connection.execute(
        "SELECT id FROM revenue_invoice_lines WHERE invoice_id=?", (invoice["id"],),
    )]
    if not lines:
        raise ValueError("发票没有可对账的明细。")
    summary = settlement_summary(connection, invoice_uid, lines, invoice["gross_cents"],
                                 formal=True, due_date=invoice["due_date"])
    draft = draft_reminder({**dict(invoice), "settlement": summary}, settings["recipient"], simulation=simulation)
    cc, bcc = payer_copy_addresses(draft["recipient"], settings.get("cc", ""), settings.get("bcc", ""),
                                   simulation=simulation)
    event = {
        "mail_kind": "reminder", "invoice_uid": invoice_uid, "entity_id": entity,
        "invoice_number": invoice["invoice_number"], "payer_name": invoice["legal_name"],
        "outstanding_cents": draft["outstanding_cents"], "due_date": draft["due_date"],
        "recipient": draft["recipient"], "cc": ", ".join([FINANCE_COPY_ADDRESS, *cc]),
        "bcc": ", ".join(bcc), "settings_revision": settings["revision"], "transport": mode,
        "routing": "payer", "document_uid": invoice["document_uid"], "attachment_sha256": invoice["sha256"],
        "message": {
            "sender": SENDER,
            "subject": ("TEST ONLY | " if simulation else "") + draft["subject"],
            "body": ("TEST ONLY - simulated payment reminder.\n\n" if simulation else "") + draft["body"],
            "attachment_name": f'{invoice["invoice_number"]}.pdf',
        },
    }
    if invoice["action"] == ISSUE_ACTIONS[1]:
        link = connection.execute(
            "SELECT contract_draft_uid,draft_uid FROM revenue_authority_invoices WHERE invoice_id=?",
            (invoice["id"],),
        ).fetchone()
        if not link:
            raise ValueError("发票缺少教育局签发记录。")
        event["authority_draft"] = list(link)
    elif invoice["action"] == ISSUE_ACTIONS[2]:
        issuance = json.loads(invoice["after_json"])
        event["institution_draft"] = [issuance["contract_draft_uid"], issuance["draft_uid"]]
    if not payer_invoice_approved(connection, event, simulation):
        raise ValueError("发票的付款主体或原版附件无法核对。")
    return {**event, "digest": hashlib.sha256(canonical_json(event).encode()).hexdigest()}


def queue_reminder_mail(repository, invoice_uid, actor, simulation, digest, key):
    if not key or not digest:
        raise ValueError("请先预览并确认催款邮件。")
    connection = repository.connection
    owns_transaction = not connection.in_transaction
    if owns_transaction:
        connection.execute("BEGIN IMMEDIATE")
    try:
        draft = preview_reminder_mail(connection, invoice_uid, simulation)
        if draft["digest"] != digest:
            raise ValueError("余额、到期日或收票邮箱已变更，请重新预览。")
        existing = next((record for record in reminder_mail_history(connection, invoice_uid)
                         if record["outstanding_cents"] == draft["outstanding_cents"]
                         and record["status"] != "cancelled"), None)
        result = existing or repository.command(
            idempotency_key=f"school-reminder-mail:{key}", command_type=QUEUED,
            aggregate_type="invoice", payload={"invoice_uid": invoice_uid, "digest": digest},
            actor_user_id=actor, operation=lambda: {**draft, "uid": new_uid("reminder"), "actor": actor},
        )
        if owns_transaction:
            connection.commit()
        return result
    except BaseException:
        if owns_transaction:
            connection.rollback()
        raise


def reminder_mail_history(connection, invoice_uid):
    if not invoice_uid:
        return []
    rows = connection.execute(
        """SELECT aggregate_uid FROM revenue_outbox_events WHERE event_type=?
             AND json_extract(payload_json,'$.mail_kind')='reminder'
             AND json_extract(payload_json,'$.invoice_uid')=? ORDER BY id DESC""",
        (QUEUED, invoice_uid),
    )
    return [mail_status(connection, row[0]) for row in rows]


def _reminder_current(connection, event):
    from revenue.school_invoice_corrections import has_adjustment

    if has_adjustment(connection, event.get("invoice_uid") or event.get("uid")):
        return False
    if event.get("mail_kind") != "reminder":
        return True
    try:
        current = preview_reminder_mail(connection, event["invoice_uid"], event["transport"] == "mock")
    except ValueError:
        return False
    return current["digest"] == event["digest"]


def mail_status(connection, invoice_uid):
    row = connection.execute(
        """SELECT * FROM revenue_outbox_events WHERE event_type=? AND aggregate_uid=?""",
        (QUEUED, invoice_uid),
    ).fetchone()
    if row is None:
        return None
    attempts = [
        {**json.loads(record["after_json"]), "occurred_at": record["occurred_at"]}
        for record in connection.execute(
            """SELECT after_json,occurred_at FROM revenue_audit_events
               WHERE action=? AND aggregate_uid=? ORDER BY id""", (ATTEMPTED, invoice_uid),
        )
    ]
    event = json.loads(row["payload_json"])
    if row["dispatched_at"]:
        status = "sent"
    elif row["last_error_code"] == "smtp_inflight":
        started = datetime.fromisoformat(attempts[-1]["occurred_at"])
        status = "sending" if datetime.now(timezone.utc) - started < timedelta(minutes=3) else "needs_review"
    elif row["last_error_code"] in {"settings_changed","smtp_disabled","smtp_limit","smtp_recipient_not_allowed","smtp_invoice_not_approved","reminder_changed"}:
        status = "cancelled"
    elif row["last_error_code"] in {"simulation_mailbox_needs_review","smtp_uncertain"}:
        status = "needs_review"
    elif event.get("transport", "mock") == "mock" and not _settings_match(connection, event):
        status = "cancelled"
    elif row["last_error_code"]:
        status = "failed"
    else:
        status = "pending"
    return {**event, "status": status, "attempt_count": row["attempt_count"],
            "queued_at": row["created_at"], "sent_at": row["dispatched_at"], "attempts": attempts}


def invoice_mail_history(connection, entity_ids, simulation, *, number="", start=None, end=None,
                         status="", offset=0, limit=30):
    if not entity_ids:
        return [], False
    marks = ",".join("?" for _ in entity_ids)
    filters = [f"i.revenue_entity_id IN ({marks})"]
    params = [ATTEMPTED, QUEUED, *ISSUE_ACTIONS, int(simulation), *entity_ids]
    if number:
        filters.append("instr(upper(i.invoice_number), upper(?)) > 0")
        params.append(number)
    melbourne = ZoneInfo("Australia/Melbourne")
    if start:
        filters.append("history_at >= ?")
        params.append(datetime.combine(start, datetime.min.time(), melbourne).astimezone(timezone.utc).isoformat())
    if end:
        filters.append("history_at < ?")
        params.append(datetime.combine(end + timedelta(days=1), datetime.min.time(), melbourne)
                      .astimezone(timezone.utc).isoformat())
    matches = connection.execute(
        """WITH history AS (
            SELECT o.aggregate_uid AS uid,i.invoice_number,i.revenue_entity_id,e.legal_name,
                   coalesce(o.dispatched_at,
                       (SELECT a.occurred_at FROM revenue_audit_events a
                         WHERE a.aggregate_uid=o.aggregate_uid AND a.action=? ORDER BY a.id DESC LIMIT 1),
                       o.created_at) AS history_at
              FROM revenue_outbox_events o JOIN revenue_invoices i
                ON i.uid=coalesce(json_extract(o.payload_json,'$.invoice_uid'),o.aggregate_uid)
              JOIN revenue_entities e ON e.id=i.revenue_entity_id
             WHERE o.event_type=? AND EXISTS (
                   SELECT 1 FROM revenue_audit_events a WHERE a.aggregate_uid=i.uid
                     AND a.action IN (?,?,?)
                     AND json_extract(a.after_json,'$.simulation')=?)
        ) SELECT * FROM history i WHERE """ + " AND ".join(filters) + " ORDER BY history_at DESC,uid DESC",
        params,
    )
    entries = []
    for row in matches:
        record = mail_status(connection, row["uid"])
        if status and record["status"] != status:
            continue
        if offset:
            offset -= 1
            continue
        if len(entries) == limit:
            return entries, True
        entries.append({**record, "school": row["legal_name"], "history_at": row["history_at"]})
    return entries, False


def retry_mail(repository, invoice_uid, entity_id, actor, key, attempt_count):
    payload = dict(uid=invoice_uid, entity_id=entity_id, attempt_count=attempt_count, actor=actor)

    def operation():
        event = mail_status(repository.connection, invoice_uid)
        if (not event or event["entity_id"] != entity_id or event["status"] != "failed"
                or event["attempt_count"] != attempt_count or not _settings_match(repository.connection, event)
                or not _reminder_current(repository.connection, event)):
            raise ValueError("邮件状态已变更，请刷新后再重试。")
        repository.connection.execute(
            """UPDATE revenue_outbox_events SET last_error_code=NULL
               WHERE event_type=? AND aggregate_uid=?""", (QUEUED, invoice_uid),
        )
        return payload

    return repository.command(
        idempotency_key=f"invoice-mail-retry:{key}" if key else "", command_type=RETRY,
        aggregate_type="invoice", payload=payload, actor_user_id=actor, operation=operation,
    )


def _message_fields(event, sender=None):
    number = event["invoice_number"]
    amount = f"{event['gross_cents'] // 100:,}.{event['gross_cents'] % 100:02d}"
    production = event.get("transport") == "production"
    payer_name = event.get("payer_name")
    if production:
        subject = f"Commission invoice {number} | {payer_name or 'Toorak College'}"
    elif payer_name:
        subject = f"TEST ONLY | Commission invoice {number} | {payer_name}"
    elif sender:
        subject = f"TEST ONLY | CRM Queue | Toorak | AUD {amount} | {number}"
    else:
        subject = f"TEST ONLY | Commission invoice {number}"
    notice = "" if production else "TEST ONLY - simulated school commission invoice.\n\n"
    body = (
        notice + "Dear Accounts Payable team,\n\n"
        f"Please find attached commission invoice {number} for AUD {amount}.\n"
        "Please acknowledge receipt and quote the invoice number in your remittance advice.\n\n"
        "Kind regards,\nAAIE Accounts Receivable\n"
    )
    if event.get("act_initial"):
        subject = f"{'' if production else 'TEST ONLY | '}ACT Initial Invoice {number}"
        body = (notice + "Dear ACT team,\n\n"
                f"Attached is Initial Invoice {number} for assessment of AUD {amount}. "
                "No payment is due. Please confirm the assessed amount in writing.\n\n"
                "Kind regards,\nAAIE Accounts Receivable\n")
    return {
        "sender": sender or "AAIE Accounts Receivable <invoices@aaie.example.test>",
        "subject": subject, "body": body, "attachment_name": f"{number}.pdf",
    }


def payer_invoice_mail_preview(payer_name, gross_cents, *, simulation):
    return _message_fields({
        "invoice_number": "DRAFT", "gross_cents": gross_cents,
        "payer_name": " ".join(payer_name.split()),
        "transport": "mock" if simulation else "production",
    }, SENDER)


def _message(event, created_at, pdf, sender=None):
    fields = event.get("message") or _message_fields(event, sender)
    message = EmailMessage(policy=policy.SMTP)
    message["From"] = fields["sender"]
    message["To"] = event["recipient"]
    if event.get("transport") in {"mock", "production"} and event.get("cc"):
        message["Cc"] = event["cc"]
    message["Subject"] = fields["subject"]
    message["Date"] = format_datetime(datetime.fromisoformat(created_at))
    message["Message-ID"] = _message_id(event, sender)
    message.set_content(fields["body"])
    message.add_attachment(pdf, maintype="application", subtype="pdf", filename=fields["attachment_name"])
    message.set_boundary(f"aaie-invoice-{event['uid']}")
    return message.as_bytes()


def _message_id(event, sender):
    domain = sender.rsplit("@", 1)[1] if sender else "aaie.example.test"
    return f"<{event['uid']}@{domain}>"


def _verified_pdf(connection, root, event):
    document = connection.execute(
        """SELECT d.*
           FROM revenue_invoices i JOIN revenue_documents d ON d.id=i.document_id
           WHERE i.uid=? AND i.revenue_entity_id=? AND i.status='issued'
             AND d.uid=? AND d.document_kind=?""",
        (event.get("invoice_uid", event["uid"]), event["entity_id"], event["document_uid"], FORMAL_INVOICE_KIND),
    ).fetchone()
    if event.get("act_initial"):
        document = _act_initial_document(connection, event["document_uid"], event["transport"] == "mock")
    if not document or event.get("attachment_sha256", document["sha256"]) != document["sha256"]:
        raise StorageUnavailable()
    def query_all(sql, params=()):
        return connection.execute(sql, params).fetchall()

    path = resolve_location(document, query_all)
    if str(path).endswith(SUFFIX):
        return read_invoice_pdf(path,document["sha256"],document["size_bytes"])
    if root is None:
        raise StorageUnavailable()
    return read_secure(root, path, document["sha256"], document["size_bytes"])


def _deliver(connection, root, row, event, authorized, *, mock_writable_mount=None):
    if root is None:
        return ("failed", "simulation_mailbox_unavailable", None) if authorized else (
            "needs_review", "simulation_mailbox_needs_review", None
        )
    mailbox = root / "school-invoice-test-mailbox"
    filename = event["uid"] + ".eml"
    if not authorized and not lexists(mailbox / filename):
        return "cancelled", "settings_changed", None
    digest = None
    try:
        pdf = _verified_pdf(connection, root, event)
        digest = hashlib.sha256(pdf).hexdigest()
        content = _message(event, row["created_at"], pdf)
        storage = {"writable_mount":mock_writable_mount} if mock_writable_mount else {}
        if authorized:
            write_immutable(mailbox, filename, content, **storage)
        else:
            # Recover a prior durable local write before applying a setting change.
            read_secure(root, mailbox / filename, hashlib.sha256(content).hexdigest(),
                        len(content), max_bytes=len(content), **storage)
    except (OSError, StorageUnavailable):
        if not authorized or lexists(mailbox / filename):
            return "needs_review", "simulation_mailbox_needs_review", digest
        return "failed", "simulation_mailbox_unavailable", digest
    return "sent", None, digest


def _dispatch(repository, root, row, event, *, mock_writable_mount=None):
    connection = repository.connection
    authorized = _settings_match(connection, event)
    if event.get("routing") == "payer":
        authorized = authorized and payer_invoice_approved(connection, event, True)
    current = _reminder_current(connection, event)
    authorized = authorized and current
    storage = {"mock_writable_mount":mock_writable_mount} if mock_writable_mount else {}
    result, error, pdf_digest = _deliver(connection, root, row, event, authorized, **storage)
    if not current and result == "cancelled":
        error = "reminder_changed"
    attempt = row["attempt_count"] + int(authorized or result == "sent")
    now = repository.now()
    connection.execute(
        """UPDATE revenue_outbox_events SET dispatched_at=?,attempt_count=?,last_error_code=? WHERE id=?""",
        (now if result == "sent" else None, attempt, error, row["id"]),
    )
    detail = dict(result=result, attempt=attempt, error=error, recipient=event["recipient"],
                  cc=event.get("cc"), message_id=_message_id(event, None), pdf_sha256=pdf_digest,
                  document_uid=event["document_uid"], simulation=True)
    connection.execute(
        """INSERT INTO revenue_audit_events(uid,action,aggregate_type,aggregate_uid,after_json,actor_user_id,occurred_at)
           VALUES(?,?,'invoice',?,?,?,?)""",
        (new_uid("audit"), ATTEMPTED, event["uid"], canonical_json(detail), event["actor"], now),
    )
    return detail


def _settings_match(connection, event):
    settings = mail_settings(connection, event["entity_id"])
    confirmed_mail = (event.get("routing") == "payer"
                      and event.get("mail_kind") in {"reminder", "manual_invoice"})
    return ((settings["enabled"] or confirmed_mail) and settings["verified"]
            and settings["revision"] == event["settings_revision"]
            and settings.get("delivery_recipient",settings["recipient"]) == event["recipient"]
            and settings.get("transport", "mock") == event.get("transport", "mock")
            and settings.get("routing") == event.get("routing")
            and (event.get("routing") != "payer" or _approved_copies(settings, event))
            and (event.get("transport") != "production" or event.get("routing") == "payer"
                 or event.get("cc") == FINANCE_COPY_ADDRESS))


def _approved_copies(settings, event):
    try:
        cc, bcc = payer_copy_addresses(
            event["recipient"], settings.get("cc", ""), settings.get("bcc", ""),
            simulation=event.get("transport", "mock") == "mock",
        )
    except ValueError:
        return False
    return (event.get("cc") == ", ".join([FINANCE_COPY_ADDRESS, *cc])
            and event.get("bcc", "") == ", ".join(bcc))


def _smtp_audit(repository, event, attempt, result, **detail):
    repository.connection.execute(
        """INSERT INTO revenue_audit_events(uid,action,aggregate_type,aggregate_uid,after_json,actor_user_id,occurred_at)
           VALUES(?,?,'invoice',?,?,?,?)""",
        (new_uid("audit"), ATTEMPTED, event["uid"], canonical_json({
            "result": result, "attempt": attempt, "recipient": event["recipient"], "cc": event.get("cc"),
            "document_uid": event["document_uid"], "transport": event.get("transport","smtp"),
            "settings_revision":event["settings_revision"], **detail,
        }), event["actor"], repository.now()),
    )


def payer_invoice_approved(connection, event, simulation):
    """Require the immutable issuance audit and the current payer binding."""
    if event.get("routing") != "payer" or not _approved_copies(mail_settings(connection, event["entity_id"]), event):
        return False
    if event.get("act_initial"):
        document = _act_initial_document(connection, event["document_uid"], simulation)
        return bool(document and document["revenue_entity_id"] == event["entity_id"]
                    and document["uid"] == event["uid"] and document["sha256"] == event["attachment_sha256"])
    row = connection.execute(
        """SELECT i.id,i.revenue_entity_id,a.action,a.after_json
             FROM revenue_invoices i JOIN revenue_documents d ON d.id=i.document_id
             JOIN revenue_entities e ON e.id=i.revenue_entity_id
             JOIN revenue_audit_events a ON a.aggregate_uid=i.uid
            WHERE i.uid=? AND i.revenue_entity_id=? AND i.status='issued' AND e.status='active'
              AND d.uid=? AND d.document_kind=? AND d.sha256=?
              AND a.action IN (?,?,?) AND json_extract(a.after_json,'$.simulation')=?""",
        (event.get("invoice_uid") or event["uid"], event["entity_id"], event["document_uid"], FORMAL_INVOICE_KIND,
         event["attachment_sha256"], *ISSUE_ACTIONS, int(simulation)),
    ).fetchone()
    if not row:
        return False
    try:
        payer_mail_addresses(event["recipient"], simulation=simulation)
    except ValueError:
        return False
    if row["action"] == ISSUE_ACTIONS[1]:
        return bool(connection.execute(
            """SELECT 1 FROM revenue_authority_invoices a JOIN revenue_authority_payers p
                   ON p.state_code=a.state_code AND p.revenue_entity_id=?
                WHERE a.invoice_id=? AND NOT EXISTS (
                    SELECT 1 FROM revenue_audit_events t
                    WHERE t.action='institution_commission_terms_confirmed'
                      AND t.aggregate_uid=a.contract_draft_uid
                      AND json_extract(t.after_json,'$.payment_mode')='rcti_quarterly'
                )""", (event["entity_id"], row["id"]),
        ).fetchone())
    if row["action"] == ISSUE_ACTIONS[2]:
        issuance = json.loads(row["after_json"])
        target = issuance.get("target")
        if (not isinstance(target, list) or len(target) != 2 or
                issuance.get("entity_id") != event["entity_id"] or event.get("institution_draft") != [
                    issuance.get("contract_draft_uid"), issuance.get("draft_uid")]):
            return False
        column = {"school": "school_id", "provider": "higher_education_provider_id"}.get(target[0])
        if not column:
            return False
        return bool(connection.execute(
            f"""SELECT 1 FROM revenue_entity_provider_links
                 WHERE {column}=? AND revenue_entity_id=? AND effective_to IS NULL""",
            (target[1], event["entity_id"]),
        ).fetchone())
    manual_kind = "school_manual_test" if simulation else "school_manual"
    return bool(connection.execute(
        """SELECT EXISTS(SELECT 1 FROM revenue_invoice_lines WHERE invoice_id=?)
              AND NOT EXISTS (
                  SELECT 1 FROM revenue_invoice_lines bad
                  LEFT JOIN revenue_claims bc ON bc.uid=bad.source_uid
                  WHERE bad.invoice_id=? AND bad.source_kind<>?
                    AND (bad.source_kind!='claim' OR bc.id IS NULL
                         OR bc.revenue_entity_id!=? OR bc.status!='issued'))""",
        (row["id"], row["id"], manual_kind, event["entity_id"]),
    ).fetchone()[0])


def _smtp_invoice_approved(connection, event, transport):
    if transport.recipient is None:
        return payer_invoice_approved(connection, event, transport.simulation)
    if event.get("routing") == "payer":
        return False
    lines = connection.execute(
        """SELECT l.source_uid FROM revenue_invoices i JOIN revenue_invoice_lines l ON l.invoice_id=i.id
           JOIN revenue_documents d ON d.id=i.document_id
           WHERE i.uid=? AND i.revenue_entity_id=? AND i.status='issued'
             AND d.uid=? AND l.source_kind='claim'
             AND EXISTS (SELECT 1 FROM revenue_audit_events a WHERE a.aggregate_uid=i.uid
                         AND a.action='school_commission_invoice_issued'
                         AND json_extract(a.after_json,'$.simulation')=?)
             AND EXISTS (SELECT 1 FROM revenue_claims c WHERE c.uid=l.source_uid
                         AND c.revenue_entity_id=i.revenue_entity_id AND c.status='issued')
           ORDER BY l.source_uid""", (event["uid"],event["entity_id"],event["document_uid"],transport.simulation),
    )
    return tuple(row[0] for row in lines) in transport.claim_sets


def _claim_smtp(repository, row, event, transport):
    connection = repository.connection
    prior = connection.execute(
        """SELECT count(DISTINCT aggregate_uid),
                  coalesce(max(CASE WHEN aggregate_uid=? THEN 1 ELSE 0 END),0)
           FROM revenue_audit_events WHERE action=?
             AND json_extract(after_json,'$.result')='sending'
             AND json_extract(after_json,'$.transport')=?
             AND (?='smtp' OR json_extract(after_json,'$.settings_revision')=?)""",
        (event["uid"],ATTEMPTED,transport.mode,transport.mode,event["settings_revision"]),
    ).fetchone()
    error = None
    if (not _settings_match(connection, event)
            or (transport.recipient is not None and event["recipient"] != transport.recipient)):
        error = "settings_changed"
    elif not _smtp_invoice_approved(connection,event,transport):
        error = "smtp_invoice_not_approved"
    elif not _reminder_current(connection, event):
        error = "reminder_changed"
    elif transport.limit is not None and prior[0] >= transport.limit and not prior[1]:
        error = "smtp_limit"
    attempt = row["attempt_count"] + int(error is None)
    connection.execute("UPDATE revenue_outbox_events SET last_error_code=?,attempt_count=? WHERE id=?",
                       (error or "smtp_inflight", attempt, row["id"]))
    _smtp_audit(repository,event,attempt,"cancelled" if error else "sending",
                message_id=_message_id(event,transport.sender),error=error)
    return error is None


def _submit_smtp(repository, root, row, event, transport, eligible):
    connection = repository.connection
    digest = None
    try:
        pdf = _verified_pdf(connection,root,event)
    except (OSError, StorageUnavailable):
        result,error,code = "failed","smtp_attachment_unavailable",None
    else:
        digest = hashlib.sha256(pdf).hexdigest()
        content = _message(event,row["created_at"],pdf,transport.sender)

        def allowed():
            return (eligible(event) and _settings_match(connection,event)
                    and _smtp_invoice_approved(connection,event,transport)
                    and _reminder_current(connection,event))

        copies = {}
        if event.get("routing") == "payer" and (event.get("cc") != FINANCE_COPY_ADDRESS or event.get("bcc")):
            copies = {"cc": event["cc"], "bcc": event.get("bcc", "")}
        result,error,code = transport.submit(event["recipient"],content,allowed,**copies)
        if result == "cancelled" and error == "smtp_disabled" and not _reminder_current(connection, event):
            error = "reminder_changed"
    accepted_at = repository.now() if result == "sent" else None
    attempt = row["attempt_count"]+1
    for retry in range(5):
        try:
            with repository.transaction():
                update = connection.execute(
                    """UPDATE revenue_outbox_events SET last_error_code=?,dispatched_at=?
                       WHERE id=? AND attempt_count=? AND last_error_code='smtp_inflight'""",
                    (error,accepted_at,row["id"],attempt),
                )
                if update.rowcount != 1:
                    raise ValueError("SMTP queue reservation changed")
                _smtp_audit(repository,event,attempt,result,error=error,smtp_code=code,
                            message_id=_message_id(event,transport.sender),pdf_sha256=digest)
            break
        except sqlite3.OperationalError as failure:
            connection.rollback()
            if retry == 4 or (getattr(failure,"sqlite_errorcode",0) & 255) != sqlite3.SQLITE_BUSY:
                raise
            sleep(0.25)
    return {"result":result,"error":error}


def dispatch_next(repository, root, eligible, *, smtp=None, mock_writable_mount=None):
    """Process one eligible message under the SQLite writer lock.

    Mailbox publication uses a stable filename and deterministic bytes, so an
    interrupted database commit can replay without creating another message.
    """
    connection = repository.connection
    pending = """SELECT * FROM revenue_outbox_events WHERE event_type=?
                 AND dispatched_at IS NULL AND last_error_code IS NULL ORDER BY id"""
    if connection.execute(pending + " LIMIT 1", (QUEUED,)).fetchone() is None:
        return None
    connection.execute("BEGIN IMMEDIATE")
    try:
        for row in connection.execute(pending, (QUEUED,)):
            event = json.loads(row["payload_json"])
            if not eligible(event) or event.get("transport","mock") != (smtp.mode if smtp else "mock"):
                continue
            if smtp is None:
                storage = {"mock_writable_mount":mock_writable_mount} if mock_writable_mount else {}
                result = _dispatch(repository, root, row, event, **storage)
                connection.commit()
                return result
            claimed = _claim_smtp(repository,row,event,smtp)
            connection.commit()
            if claimed:
                return _submit_smtp(repository,root,row,event,smtp,eligible)
            return {"result":"cancelled"}
        connection.commit()
    except BaseException:
        connection.rollback()
        raise
    return None
