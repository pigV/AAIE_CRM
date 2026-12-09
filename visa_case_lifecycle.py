"""Audited soft deletion of unsubmitted Visa cases, without changing evidence or fees.

The caller owns authentication, module permissions, CSRF and the transaction.
An explicit authorization callback binds the requested case to that caller.
"""
from contextlib import contextmanager
from datetime import datetime
import json

from business_changes.commands import Mutation
from business_changes.contracts import Subject
from business_changes.domain import run_domain_write
from business_changes.visa_domains import case_scopes, case_snapshot


_PREPARATION_STATUSES = {'', 'draft', 'information collection', 'documents preparing', 'ready to lodge'}
_FINAL_RESULTS = {'granted', 'refused', 'withdrawn', 'grant', 'refusal'}


def archive_block_reason(conn, case):
    """Explain why a case needs a formal correction rather than draft deletion."""
    if case.get('archived_at'):
        return ''
    if str(case.get('status') or '').strip().lower() not in _PREPARATION_STATUSES:
        return '该案件已进入递交或结果处理，不能作为误建草稿删除。'
    if any(str(case.get(key) or '').strip() for key in (
            'actual_lodgement_date', 'lodgement_date', 'submitted_date',
            'lodgement_recorded_at', 'grant_date', 'refusal_date', 'result_date')):
        return '该案件已有递交或结果记录，不能直接删除。'
    if any(str(case.get(key) or '').strip().lower() in _FINAL_RESULTS
           for key in ('result_status', 'decision_status', 'final_result', 'visa_status')):
        return '该案件已有签证结果，不能直接删除。'
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    for table in ('visa_decision_events', 'visa_case_confirmed_decisions', 'visa_immi_submissions'):
        if table in tables and conn.execute(
                'SELECT 1 FROM ' + table + ' WHERE visa_case_id=? LIMIT 1', (case['id'],)).fetchone():
            return '该案件已有正式递交或保留的签证结果，不能直接删除。'
    if 'visa_result_status_current' in tables:
        row = conn.execute('SELECT effective_result FROM visa_result_status_current WHERE visa_case_id=?',
                           (case['id'],)).fetchone()
        if row and str(row[0] or '').strip().lower() in _FINAL_RESULTS:
            return '该案件已有签证结果，不能直接删除。'
    # Staff-confirmed active outcome files can be authoritative before legacy
    # case fields catch up. Read saved ownership/classification, never file/OCR.
    if 'visa_case_documents' in tables:
        from visa_document_lifecycle import active_documents
        if any(doc['authority_category'] in {'grant_letter', 'refusal_letter', 'withdrawal_confirmation'}
               for doc in active_documents(conn, case['id'])):
            return '该案件已有工作人员确认的签证结果材料，不能直接删除。'
    return ''


@contextmanager
def _atomic(conn):
    conn.execute('SAVEPOINT visa_case_archive')
    try:
        yield
        conn.execute('RELEASE SAVEPOINT visa_case_archive')
    except BaseException:
        conn.execute('ROLLBACK TO SAVEPOINT visa_case_archive')
        conn.execute('RELEASE SAVEPOINT visa_case_archive')
        raise


def archive_case(conn, case_id, *, actor_user_id, occurred_at, reason, authorize):
    """Archive one unsubmitted case; retry returns the retained archive timestamp.

    ``authorize(conn, case_dict)`` must raise PermissionError unless the current
    staff member may edit this exact case. No documents, events, cycle states,
    receivables, payments or idempotency receipts are removed or rewritten.
    """
    if isinstance(case_id, bool) or not str(case_id).isascii() or not str(case_id).isdigit() or int(case_id) < 1:
        raise ValueError('有效的 Visa Case 编号为必填。')
    if isinstance(actor_user_id, bool) or not conn.execute('SELECT 1 FROM users WHERE id=?', (actor_user_id,)).fetchone():
        raise ValueError('有效的工作人员身份为必填。')
    reason = str(reason or '').strip()
    if not reason or len(reason) > 1000:
        raise ValueError('请填写删除原因（最多 1000 字）。')
    try:
        datetime.fromisoformat(occurred_at)
    except (ValueError, TypeError):
        raise ValueError('有效的操作时间为必填。') from None
    if not callable(authorize):
        raise PermissionError('Case authorization is required.')

    def operation(view):
        cursor = view.execute('SELECT * FROM visa_cases WHERE id=?', (int(case_id),))
        row = cursor.fetchone()
        if row is None:
            raise ValueError('Visa Case 不存在。')
        case = dict(zip((column[0] for column in cursor.description), row))
        authorize(view, case)
        if case.get('archived_at'):
            return {'id': int(case_id), 'archived_at': case['archived_at']}
        blocked = archive_block_reason(view, case)
        if blocked:
            raise ValueError(blocked)
        with _atomic(view):
            changed = view.execute('UPDATE visa_cases SET archived_at=?,updated_at=? WHERE id=? AND archived_at IS NULL',
                                   (occurred_at, occurred_at, int(case_id)))
            if changed.rowcount != 1:
                raise ValueError('案件已改变，请刷新后核对。')
            before = {'archived_at': None, 'status': case.get('status')}
            after = {'archived_at': occurred_at, 'reason': reason}
            view.execute('''INSERT INTO visa_document_audit(
                visa_case_id,document_id,action,before_json,after_json,actor_user_id,occurred_at)
                VALUES(?,NULL,'case_archived',?,?,?,?)''',
                (int(case_id), json.dumps(before, ensure_ascii=False, sort_keys=True),
                 json.dumps(after, ensure_ascii=False, sort_keys=True), actor_user_id, occurred_at))
        return {'id': int(case_id), 'archived_at': occurred_at}

    return run_domain_write(
        conn, event_type='visa.case_archived', actor_kind='user', actor_ref=str(actor_user_id),
        capture=lambda view: case_snapshot(view, int(case_id)), operation=operation,
        describe=lambda view, result, before, after: Mutation(
            'visa.case_archived', Subject('visa_case', str(int(case_id))),
            case_scopes(view, after[0]), case_scopes(view, before[0])),
    )
