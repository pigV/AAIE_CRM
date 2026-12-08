"""Staff-selected conditional materials, retained in the existing Case audit."""
import json
from visa_documents_candidate import _actor, _atomic, _audit, _case

ACTION = 'conditional_material_requested'


def requested_material_ids(conn, case_id):
    """Only this Case's latest explicit selections affect presentation."""
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='visa_document_audit'").fetchone():
        return set()
    selected = set()
    for row in conn.execute('SELECT after_json FROM visa_document_audit WHERE visa_case_id=? AND action=? ORDER BY id',
                            (int(case_id), ACTION)):
        try:
            value = json.loads(row[0]); item = value['item_id']
            if type(item) is not int or item < 1 or type(value.get('requested')) is not bool:
                continue
            if value['requested']: selected.add(item)
            else: selected.discard(item)
        except (ValueError, TypeError, KeyError):
            continue
    return selected


from business_changes.visa_domains import synchronized_visa_write


@synchronized_visa_write
def set_material_requested(conn, case_id, item_id, requested, *, actor_user_id, occurred_at):
    """Select an optional condition without changing receipt or required status.

    The owning HTTP boundary checks Visa write permissions and CSRF. No schema,
    files or user notes change; a repeat selection adds no duplicate audit row.
    """
    _actor(conn, actor_user_id, occurred_at)
    if type(requested) is not bool:
        raise ValueError('请选择是否需要此条件材料。')
    with _atomic(conn):
        _case(conn, case_id)
        cursor = conn.execute('SELECT * FROM visa_checklist_items WHERE id=? AND visa_case_id=?', (int(item_id), int(case_id)))
        raw = cursor.fetchone()
        item = dict(zip((column[0] for column in cursor.description), raw)) if raw else None
        requirement = str((item or {}).get('requirement_status') or '').casefold()
        if not item or item.get('required') or not ('conditional' in requirement or '条件' in requirement):
            raise ValueError('只能选择当前案件的条件材料；必交材料始终保留。')
        before = int(item_id) in requested_material_ids(conn, case_id)
        if before != requested:
            _audit(conn, int(case_id), None, ACTION, {'item_id': int(item_id), 'requested': before},
                   {'item_id': int(item_id), 'requested': requested}, actor_user_id, occurred_at)
        return {'item_id': int(item_id), 'requested': requested}
