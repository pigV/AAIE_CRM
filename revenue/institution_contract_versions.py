"""Signed contract versions and version-specific payer review receipts."""

from datetime import datetime
import json
from zoneinfo import ZoneInfo

from revenue.repository import new_uid
from revenue.state_school_commission import DISCARDED_CONTRACT_UPLOAD

TARGET_FIELDS = {
    "school": "school_id",
    "provider": "higher_education_provider_id",
    "authority": "education_authority",
}
CONFIRMED = "institution_commission_terms_confirmed"
PAYER_REVIEWED = "institution_contract_payer_reviewed"


def versions(connection, target, simulation):
    """Keep signed PDFs distinct from append-only corrections of their terms."""
    field = "$." + TARGET_FIELDS[target[0]]
    rows = connection.execute(
        """SELECT d.uid AS document_uid,d.sha256,d.created_at,s.uid,s.canonical_json,
                  v.effective_from,v.effective_to,v.status
             FROM revenue_rule_snapshots s
             JOIN revenue_documents d ON d.uid=s.source_rule_uid
             LEFT JOIN revenue_contract_versions v ON v.document_id=d.id AND v.status IN ('active','expired','superseded')
            WHERE s.rule_kind='commission' AND d.document_kind='school_commission_signed_contract'
              AND json_extract(s.canonical_json,?)=?
              AND json_extract(s.canonical_json,'$.pilot_simulation')=?
              AND json_extract(s.canonical_json,'$.signed_confirmed')=1
              AND NOT EXISTS(SELECT 1 FROM revenue_audit_events x
                              WHERE x.action=? AND x.aggregate_uid=s.uid)
            ORDER BY s.id""", (field, target[1], int(simulation), DISCARDED_CONTRACT_UPLOAD),
    ).fetchall()
    result = {}
    for row in rows:
        entry = dict(row)
        config = json.loads(entry.pop("canonical_json"))
        corrections = [
            {**json.loads(raw), "reviewed_at": stamp} for stamp, raw in connection.execute(
                """SELECT occurred_at,after_json FROM revenue_audit_events
                     WHERE action=? AND aggregate_uid=? ORDER BY id""", (CONFIRMED, entry["uid"]),
            )
        ]
        entry.update(
            terms=corrections[-1] if corrections else None, revisions=corrections,
            renewal_of=config.get("renewal_of"), review_required=bool(config.get("payer_review_required")),
        )
        prior = result.get(entry["document_uid"])
        if not prior or (entry["terms"] and not prior["terms"]):
            result[entry["document_uid"]] = entry
    return list(result.values())


def period(version):
    terms = version["terms"] or {}
    return terms.get("start", version["effective_from"]), terms.get("end", version["effective_to"])


def validate_renewal(connection, target, simulation, *, predecessor=None, draft_uid=None):
    entries = versions(connection, target, simulation)
    confirmed = [item for item in entries if period(item)[0]]
    if not confirmed:
        raise ValueError("找不到已确认的原合同，不能发起续约。")
    latest = max(confirmed, key=lambda item: period(item)[0])
    if predecessor is not None and latest["document_uid"] != predecessor:
        raise ValueError("最新合同版本已变化，请返回合同详情重新核对。")
    if any(not period(item)[0] and item["uid"] != draft_uid for item in entries):
        raise ValueError("该机构已有待核对合同，请先处理原草稿。")
    return latest


def validate_period(connection, target, simulation, draft_uid, start, end, *, predecessor=None):
    if start > end:
        raise ValueError("合同到期日不得早于生效日。")
    if predecessor:
        latest = validate_renewal(connection, target, simulation, predecessor=predecessor, draft_uid=draft_uid)
        if start <= (period(latest)[1] or "9999-12-31"):
            raise ValueError("续约生效日与上一版合同重叠，请核对签署原件和有效期。")
    for item in versions(connection, target, simulation):
        old_start, old_end = period(item)
        if item["uid"] != draft_uid and old_start and start <= (old_end or "9999-12-31") and end >= old_start:
            raise ValueError("合同有效期与该机构已有版本重叠，请核对。")


def payer_review(connection, draft_uid, revision=None):
    rows = connection.execute(
        """SELECT after_json FROM revenue_audit_events
            WHERE action=? AND aggregate_uid=? ORDER BY id DESC""", (PAYER_REVIEWED, draft_uid),
    )
    for (payload,) in rows:
        review = json.loads(payload)
        if revision is None or review["terms_revision"] == revision:
            return review
    return None


def payer_snapshot(connection, target, terms, simulation):
    from revenue.authority_formal import authority_payer
    from revenue.invoice_billing_details import billing_details
    from revenue import vic_rcti

    if terms.get("payment_mode") == vic_rcti.PAYMENT:
        return {"legal_name": terms["payer"], "payment_mode": "RCTI"}
    if target[0] == "authority":
        linked = authority_payer(connection, target[1])
        payer = dict(connection.execute("SELECT * FROM revenue_entities WHERE id=?", (linked["id"],)).fetchone()) if linked else None
    else:
        column = "school_id" if target[0] == "school" else "higher_education_provider_id"
        rows = connection.execute(
            f"""SELECT e.* FROM revenue_entities e JOIN revenue_entity_provider_links l
                 ON l.revenue_entity_id=e.id WHERE l.{column}=? AND l.effective_to IS NULL""",
            (target[1],),
        ).fetchall()
        payer = dict(rows[0]) if len(rows) == 1 else None
    if not payer or payer["status"] != "active" or payer["legal_name"].casefold() != terms["payer"].casefold():
        return None
    billing = billing_details(connection, payer["id"], simulation)
    if not billing["revision"] or not billing["address"] or not billing["recipient"] or not billing["verified"]:
        return None
    return {
        "entity_id": payer["id"], "legal_name": payer["legal_name"], "abn": payer.get("abn"),
        "bill_to": billing["name"], "address": billing["address"], "recipient": billing["recipient"],
        "billing_revision": billing["revision"], "recipient_revision": billing["settings_revision"],
    }


def confirm_payer(workflow, form, key):
    terms = workflow.terms()
    revision = form.get("terms_revision")
    reference = str(form.get("payer_reference") or "").strip()
    if not terms or revision != terms["revision"] or form.get("payer_checked") != "1" or not reference or len(reference) > 500:
        raise ValueError("请核对当前合同付款主体、抬头和税务资料，并填写凭证出处。")
    def operation():
        current = workflow.terms()
        if not current or current["revision"] != revision:
            raise ValueError("合同已变化，请重新核对付款主体。")
        snapshot = payer_snapshot(workflow.db, workflow.target, current, workflow.pilot.simulation)
        if not snapshot:
            raise ValueError("付款主体、地址或已核对收票邮箱不完整，请先保存开票资料。")
        if latest := payer_review(workflow.db, workflow.uid, revision):
            if latest["payer"] == snapshot and latest["reference"] == reference:
                return latest
        return {"uid": workflow.uid, "review_uid":new_uid("contract-payer"), "terms_revision":revision,
                "payer":snapshot, "reference":reference, "reviewed_at":workflow.repo.now()}

    return workflow.repo.command(
        idempotency_key=key, command_type=PAYER_REVIEWED, aggregate_type="institution_contract_payer",
        payload={"draft": workflow.uid, "terms_revision": revision, "reference": reference},
        actor_user_id=workflow.actor, operation=operation,
    )


def payer_review_current(workflow, terms):
    review = payer_review(workflow.db, workflow.uid, terms["revision"])
    return bool(review and review["payer"] == payer_snapshot(
        workflow.db, workflow.target, terms, workflow.pilot.simulation,
    ))


def today():
    return datetime.now(ZoneInfo("Australia/Melbourne")).date().isoformat()
