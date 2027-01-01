"""Read signed contract versions for student commission tuition review."""

import json

from revenue.state_school_commission import DISCARDED_CONTRACT_UPLOAD

TARGET_FIELDS = {
    "school": "school_id",
    "provider": "higher_education_provider_id",
    "authority": "education_authority",
}
CONFIRMED = "institution_commission_terms_confirmed"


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
