"""Evidence-backed KOKOS channel review without creating financial records."""

import unicodedata
from hashlib import sha256

from revenue.repository import canonical_json, new_uid

SAVE = "kokos_course_channel_review_saved"
DECIDE = "kokos_course_channel_review_decided"
OFFICES = {"melbourne": "Melbourne", "guangzhou": "Guangzhou", "pending": "办公室待核对"}
CHANNELS = {"kokos": "KOKOS", "direct": "AAIE 直接递交", "other": "其他代理", "pending": "待核对"}


def _required(form, key, label, limit=200):
    value = str(form.get(key) or "").strip()
    if not value or len(value) > limit or any(ord(char) < 32 for char in value):
        raise ValueError(f"请填写有效的{label}。")
    return value


def _id(form, key, label):
    value = _required(form, key, label, 12)
    if not value.isascii() or not value.isdigit() or int(value) < 1:
        raise ValueError(f"请填写有效的{label}。")
    return int(value)


def _canonical(value):
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


class KokosCourseReviews:
    def __init__(self, workspace):
        self.workspace = workspace
        self.db = workspace.db

    def _document(self, cycle, uid):
        # Historic Offers may only exist in the student document index. The reviewer
        # establishes the course and cycle from the original; the student must match.
        row = self.db.execute(
            """SELECT a.student_id, d.original_name, d.document_type FROM application_cycles a
                 JOIN students s ON s.student_id=a.student_id AND s.deleted_at IS NULL
                 JOIN student_documents d ON d.student_id=a.student_id AND d.id=?
                WHERE a.id=? AND a.education_stream='higher_education'
                  AND d.is_active=1 AND COALESCE(d.document_status,'active')='active'
                  AND d.document_type IN ('Offer','SignedOffer','OfferAcceptance','COE')
                  AND d.voided_at IS NULL""", (uid, cycle),
        ).fetchone()
        if row is None:
            raise ValueError("找不到同一学生的高教周期及有效 Offer、签署 Offer 或 CoE 凭证。")
        return dict(row)

    def save(self, form):
        cycle = _id(form, "cycle_id", "申请周期编号")
        document = _id(form, "evidence_id", "CRM 凭证编号")
        institution = _required(form, "institution", "院校")
        course = _required(form, "course", "课程段")
        office = form.get("office")
        if office not in OFFICES:
            raise ValueError("请选择凭证所载办公室。")
        request = {"cycle_id": cycle, "evidence_id": document, "institution": institution,
                   "course": course, "office": office, "note": _required(form, "evidence_note", "凭证出处", 600)}
        key = (cycle, document, _canonical(institution), _canonical(course))
        uid = "kokos-course-" + sha256(canonical_json(key).encode()).hexdigest()[:40]

        def operation():
            source = self._document(cycle, document)
            prior = next((item for item in self.workspace._records(SAVE) if item["uid"] == uid), None)
            if prior:
                if any(prior[field] != value for field, value in request.items()):
                    raise ValueError("该原件的同一课程段已列入核对，请打开原记录。")
                return prior
            return {**request, **source, "uid": uid}

        return self.workspace._command(SAVE, form, request, operation)

    def decide(self, form):
        review = _required(form, "review_uid", "课程核对记录", 90)
        previous = str(form.get("revision") or "")
        channel = form.get("channel")
        if channel not in CHANNELS or form.get("reviewed") != "1":
            raise ValueError("请先核对实际递交渠道及该课程段，再确认。")
        from revenue.master_agent_contracts import iso_date

        submitted_on = str(form.get("submitted_on") or "").strip()
        if submitted_on:
            iso_date(submitted_on, "实际递交日")
        request = {"review_uid": review, "channel": channel, "revision": previous, "submitted_on": submitted_on,
                   "decision_note": _required(form, "decision_note", "递交核对依据", 600)}

        def operation():
            item = next((entry for entry in self.rows() if entry["uid"] == review), None)
            if not item:
                raise LookupError("找不到该课程核对记录。")
            if (item["decision"] or {}).get("uid", "") != previous:
                raise ValueError("课程核对状态已变更，请刷新后重试。")
            self._document(item["cycle_id"], item["evidence_id"])
            if channel == "kokos":
                if item["office"] != "melbourne":
                    from revenue.kokos_intake import ENTITY
                    from revenue.master_agent_contracts import claim_basis

                    if item["office"] != "guangzhou" or not submitted_on or not claim_basis(
                        self.db, ENTITY, submitted_on, item["institution"], item["course"], item["office"]
                    ):
                        raise ValueError("Guangzhou 或办公室未确认的资料须先核实合同覆盖。")
                self.workspace._require_entity()
            return {**request, "uid": new_uid("kokos-course-review"), "observed_at": self.workspace.repo.now()}

        return self.workspace._command(DECIDE, form, request, operation)

    def rows(self):
        decisions = {}
        for item in self.workspace._records(DECIDE):
            decisions.setdefault(item["review_uid"], item)
        return [{**item, "decision": decisions.get(item["uid"])} for item in self.workspace._records(SAVE)]
