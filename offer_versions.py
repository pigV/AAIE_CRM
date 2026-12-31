"""The two file versions of an Offer share its existing decision record."""
from offer_acceptance import OfferAcceptanceError


FORMAL_OFFER_KINDS = {"Offer", "SignedOffer", "OfferAcceptance"}
INVALID_STATUSES = {
    "cancelled", "canceled", "rejected", "declined", "withdrawn",
    "void", "voided", "superseded", "invalid_record",
}


def _get(row, key):
    return row[key] if key in row.keys() else None


def file_versions(offer):
    """Return paths by their document role, including old signed-only records."""
    original = _get(offer, "offer_file_path") or ""
    signed = _get(offer, "signed_offer_file_path") or ""
    if not signed and _get(offer, "document_type") in {"SignedOffer", "OfferAcceptance"}:
        signed = original
    return {"unsigned": original if original != signed else "", "signed": signed}


def version_links(connection, student_id):
    if not connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='offer_document_version_links'"
    ).fetchone():
        return {}
    return dict(connection.execute("""
        SELECT l.version_offer_id,l.primary_offer_id FROM offer_document_version_links l
        JOIN offers primary_offer ON primary_offer.id=l.primary_offer_id
        JOIN offers version_offer ON version_offer.id=l.version_offer_id
             AND version_offer.student_id=primary_offer.student_id
             AND version_offer.application_cycle_id=primary_offer.application_cycle_id
        WHERE primary_offer.student_id=?
    """, (str(student_id),)).fetchall())


def decision_offer_id(connection, student_id, offer_id):
    return version_links(connection, student_id).get(int(offer_id), int(offer_id))


def _offer_for_version(connection, student_id, offer_id, *, require_active=False):
    offer = connection.execute("""
        SELECT o.*,c.status AS cycle_status
          FROM offers o
          JOIN application_cycles c ON c.id=o.application_cycle_id AND c.student_id=o.student_id
         WHERE o.id=? AND o.student_id=?
    """, (int(offer_id), str(student_id))).fetchone()
    if (not offer or offer["document_type"] not in FORMAL_OFFER_KINDS
            or str(offer["offer_status"] or "").lower() in INVALID_STATUSES):
        raise OfferAcceptanceError("invalid_offer_version", "请选择归属明确、仍有效的 Offer 文件。")
    if require_active and offer["cycle_status"] != "active":
        raise OfferAcceptanceError("inactive_offer_version", "请从当前申请轮次补传 Offer 版本。")
    branches = connection.execute("""
        SELECT transfer_branch_id FROM offer_received_events
         WHERE legacy_offer_id=? AND student_id=? AND application_cycle_id=?
           AND transfer_branch_id IS NOT NULL
        UNION
        SELECT transfer_application_id FROM case_record_links
         WHERE record_type='offer' AND record_id=? AND transfer_application_id IS NOT NULL
    """, (offer_id, str(student_id), offer["application_cycle_id"], offer_id)).fetchall()
    if len(branches) > 1:
        raise OfferAcceptanceError("ambiguous_offer_branch", "Offer 关联多个转学分支，请先核对归属。")
    return dict(offer, version_branch_id=branches[0][0] if branches else None)


def _same_offer_identity(offer, other):
    def text(value):
        return " ".join(str(value or "").split()).casefold()

    first_school = _get(offer, "school_id")
    second_school = _get(other, "school_id")
    if first_school and second_school:
        same_school = first_school == second_school
    else:
        first_name = text(_get(offer, "school_name"))
        same_school = first_name not in {"", "待确认学校"} and first_name == text(_get(other, "school_name"))
    dates_agree = all(
        not left or not right or left == right
        for left, right in (
            (_get(offer, "offer_date"), _get(other, "offer_date")),
            (_get(offer, "course_start_date"), _get(other, "course_start_date")),
        )
    )
    return same_school and dates_agree


def can_pair_versions(offer, other):
    first, second = file_versions(offer), file_versions(other)
    return (
        offer["id"] != other["id"]
        and bool(_get(offer, "application_cycle_id"))
        and _get(offer, "application_cycle_id") == _get(other, "application_cycle_id")
        and bool(first["unsigned"]) != bool(second["unsigned"])
        and bool(first["signed"]) != bool(second["signed"])
        and any(first.values()) and any(second.values())
        and _same_offer_identity(offer, other)
    )


def _save_paths(connection, offer, paths):
    connection.execute("""
        UPDATE offers SET offer_file_path=?,signed_offer_file_path=? WHERE id=? AND student_id=?
    """, (paths["unsigned"] or paths["signed"], paths["signed"], offer["id"], offer["student_id"]))


def attach_version_file(connection, student_id, offer_id, *, document_type, file_path, metadata):
    root = decision_offer_id(connection, student_id, offer_id)
    offer = _offer_for_version(connection, student_id, root, require_active=True)
    if document_type not in FORMAL_OFFER_KINDS or not _same_offer_identity(offer, metadata):
        raise OfferAcceptanceError("offer_version_mismatch", "文件类型、学校或日期与要补传的 Offer 不一致。")
    role = "unsigned" if document_type == "Offer" else "signed"
    paths = file_versions(offer)
    if paths[role] and paths[role] != str(file_path):
        raise OfferAcceptanceError("offer_version_exists", "该 Offer 已保留此版本，请核对原件。")
    if not any(paths.values()):
        raise OfferAcceptanceError("missing_original_offer", "请先上传此 Offer 的原件。")
    paths[role] = str(file_path)
    _save_paths(connection, offer, paths)
    return root


def link_existing_versions(connection, student_id, offer_id, other_id, *, actor_id, stamp):
    from offer_acceptance import active_final_offer_ids, get_current_accepted_offer

    links = version_links(connection, student_id)
    if links.get(int(offer_id)) == int(other_id) or links.get(int(other_id)) == int(offer_id):
        return decision_offer_id(connection, student_id, offer_id)
    first = _offer_for_version(connection, student_id, offer_id)
    second = _offer_for_version(connection, student_id, other_id)
    if (
        first["version_branch_id"] != second["version_branch_id"]
        or not can_pair_versions(first, second)
        or {first["id"], second["id"]} & (links.keys() | set(links.values()))
    ):
        raise OfferAcceptanceError("offer_version_mismatch", "请选择同轮次、同学校和同一份录取的两个不同版本。")
    accepted = active_final_offer_ids(connection, student_id)
    current = get_current_accepted_offer(connection, student_id)
    if current:
        accepted.add(current.offer_id)
    accepted.update(offer["id"] for offer in (first, second) if offer["offer_status"] == "accepted")
    if first["id"] in accepted and second["id"] in accepted:
        raise OfferAcceptanceError("offer_version_acceptance_conflict", "两个版本均已有接受记录，请先核对接受历史。")
    primary, version = (second, first) if second["id"] in accepted else (first, second)
    paths = {key: value or file_versions(version)[key] for key, value in file_versions(primary).items()}
    connection.execute("""
        INSERT INTO offer_document_version_links(version_offer_id,primary_offer_id,linked_by,linked_at)
        VALUES(?,?,?,?)
    """, (version["id"], primary["id"], actor_id, stamp))
    _save_paths(connection, primary, paths)
    return primary["id"]
