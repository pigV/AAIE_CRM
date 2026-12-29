"""Student-facing context labels; never alter the student's legal name."""
from html import escape
import json


_CONTEXT_LABELS = {"大学", "转学", "本地生 · 升学", "国际生 · 转学"}


def approved_student_contexts(connection, student_ids, *, cycle_id=None):
    ids = tuple(dict.fromkeys(student_ids))
    if not ids or not connection.execute("SELECT 1 FROM sqlite_master WHERE name='audit_logs'").fetchone():
        return {}
    marks = ",".join("?" for _ in ids)
    rows = connection.execute(
        """SELECT a.student_id,a.new_value FROM audit_logs a
             JOIN application_cycles cycle ON CAST(cycle.id AS TEXT)=a.record_id
                                          AND cycle.student_id=a.student_id
            WHERE a.action_type='approved_historical_student_context' AND a.module_name='Students'
              AND a.student_id IN (""" + marks + """)
              AND ((? IS NOT NULL AND cycle.id=?) OR (? IS NULL AND NOT EXISTS (
                    SELECT 1 FROM application_cycles newer WHERE newer.student_id=cycle.student_id
                      AND newer.status='active' AND newer.id>cycle.id)))
            ORDER BY a.id DESC""", (*ids, cycle_id, cycle_id, cycle_id),
    )
    labels = {}
    for student_id, value in rows:
        try:
            label = json.loads(value).get("label")
        except (TypeError, ValueError, AttributeError):
            continue
        if isinstance(label, str) and label in _CONTEXT_LABELS:
            labels.setdefault(student_id, label)
    return labels


def student_education_label(student):
    values=dict(student)
    if values.get('application_stream') != 'higher_education':
        return ''
    course_type=str(values.get('higher_education_course_type') or '').strip().casefold()
    return 'TAFE' if course_type=='tafe' else '大学'


def student_type_badge_html(student, *, approved_label=""):
    label = approved_label or student_education_label(student)
    if not label:
        return ''
    return f'<span class="status student-education-name-badge" data-student-education-kind>{escape(label)}</span>'
