"""Scope old cycle decisions before accepting a case-owned official review."""
import json
from revenue.visa_fee_policy import visa_subclass


def retained_cycle_decision(conn, case):
    row=conn.execute('SELECT * FROM visa_decision_events WHERE application_cycle_id=?',
                     (case.get('application_cycle_id'),)).fetchone()
    if row is None:return None
    return dict(row)


def is_legacy_guardian_decision(conn, case, event):
    if not event or event['visa_case_id']==case['id'] or event['student_id']!=case.get('student_id'):
        return False
    owner=conn.execute('SELECT * FROM visa_cases WHERE id=?',(event['visa_case_id'],)).fetchone()
    return bool(owner and dict(owner).get('student_id')==case.get('student_id')
        and dict(owner).get('application_cycle_id')==case.get('application_cycle_id')
        and (visa_subclass({'visa_subclass':dict(owner).get('visa_subclass'),'visa_type':dict(owner).get('visa_type')})
             or visa_subclass(dict(owner)))=='590')


def has_preserved_guardian_review(conn, case, retained):
    """A fresh explicit case review can coexist with immutable legacy 590 history."""
    if retained.get('canonical_event_id') is not None:return False
    event=retained_cycle_decision(conn,case)
    if not is_legacy_guardian_decision(conn,case,event):return False
    rows=conn.execute("""SELECT after_json FROM visa_document_audit
        WHERE visa_case_id=? AND action='legacy_guardian_decision_preserved'""",(case['id'],))
    for row in rows:
        value=json.loads(row[0])
        if value.get('event_id')==event['id'] and value.get('extraction_id')==retained['extraction_id']:
            return True
    return False
