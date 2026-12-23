"""Student category selected by staff when issuing a parent form."""

CATEGORY_LABELS = {"local": "本地生", "international": "国际生"}
REVIEW_MESSAGE = "学生类别待顾问核对，暂缓服务费和学校佣金。"
REVIEW_REASON = "student_category_review_required"
LOCAL_COMMISSION_MESSAGE = "本地生无学校佣金。"
LOCAL_COMMISSION_REASON = "local_student_no_commission"
LOCAL_FEE_POLICY = "local-student-application-v1"
LOCAL_FEE_CENTS = 240_000


def is_confirmed_local_student(visa_status):
    return str(visa_status or "").strip() in {"澳洲PR", "澳洲公民"}


def available(connection):
    return connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='parent_form_student_categories'"
    ).fetchone() is not None


def record_parent_submission(connection, token, visa_status):
    if not available(connection):
        return
    status = str(visa_status or "").strip()
    if is_confirmed_local_student(status):
        reported = "local"
    elif status == "中国护照":
        reported = "international"
    else:
        reported = "unknown"
    connection.execute(
        """UPDATE parent_form_student_categories
           SET reported_visa_status=?, reported_category=?
           WHERE token=? AND reported_category IS NULL""",
        (status, reported, token),
    )


def student_category_record(connection, student_id, cycle_id=None):
    if not available(connection):
        return None
    return connection.execute(
        """SELECT category.* FROM students student
           JOIN parent_form_tokens link ON link.student_id=student.student_id
                AND link.submitted_at IS NOT NULL
           JOIN parent_form_student_categories category ON category.token=link.token
           WHERE student.student_id=?
             AND (link.token=student.source_token OR EXISTS (
                 SELECT 1 FROM application_cycles owner
                 WHERE owner.student_id=student.student_id AND owner.parent_form_token=link.token
             ))
           ORDER BY coalesce(link.token=(
               SELECT parent_form_token FROM application_cycles
               WHERE id=? AND student_id=student.student_id
           ),0) DESC, link.submitted_at DESC, link.token LIMIT 1""",
        (student_id, cycle_id),
    ).fetchone()


def effective_category(record):
    if not record:
        return None
    if record["confirmed_category"]:
        return record["confirmed_category"]
    if record["reported_category"] != record["selected_category"]:
        return "review"
    return record["selected_category"]


def category_for_student(connection, student_id, cycle_id=None):
    return effective_category(student_category_record(connection, student_id, cycle_id))


def confirm_category(connection, student_id, token, category, actor_id, stamp):
    if not isinstance(category, str) or category not in CATEGORY_LABELS:
        raise ValueError("请选择已核实的学生类别。")
    record = student_category_record(connection, student_id)
    if not record or record["token"] != token:
        raise ValueError("该学生没有待核对的家长表单类别。")
    if record["confirmed_category"] == category:
        return False
    if effective_category(record) != "review":
        raise ValueError("学生类别已经确认，请刷新页面。")
    if connection.execute(
        """UPDATE parent_form_student_categories
           SET confirmed_category=?, confirmed_by=?, confirmed_at=?
           WHERE token=? AND confirmed_category IS NULL""",
        (category, actor_id, stamp, token),
    ).rowcount != 1:
        raise ValueError("学生类别已经确认，请刷新页面。")
    return True
