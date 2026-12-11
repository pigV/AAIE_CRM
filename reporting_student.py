"""Read-only reporting facts for student intake, CoE and accepted offers."""

from collections import defaultdict
from datetime import datetime
import re
from urllib.parse import quote

from dashboard_business_time import business_date_iso


SCHOOL_STAGES = {
    'primary': r'\b(?:primary|prep|preparatory|foundation year|kindergarten|reception)\b|小学|学前',
    'secondary': r'\b(?:secondary|high school|middle school|vce|hsc|sace|qce|wace|tce)\b|中学|高中|初中',
}
HIGHER_STAGES = {
    'foundation': r'\bfoundation\b|预科',
    'diploma': r'\bdiploma\b|文凭课程',
    'bachelor': r'\b(?:bachelor|undergraduate)\b|本科',
    'postgraduate': r'\b(?:postgraduate|masters?|doctorate|ph\.?d\.?|graduate (?:certificate|diploma))\b|研究生|硕士|博士',
}
STAGE_ORDER = ('school', 'primary', 'secondary', 'higher', 'foundation', 'diploma', 'bachelor', 'postgraduate')
OFFER_STATUS = {
    'Accepted': '已接受', 'Withdrawn': '已撤回', 'Declined': '已拒绝',
    'VOID': '已作废', 'WITHDRAWN': '已撤回', 'SUPERSEDED': '已替换',
}


def school_key(value):
    return ' '.join(str(value or '').casefold().split())


def education_stages(*values):
    """Normalize explicitly recorded school grades and higher course levels."""
    stages = set()
    for value in values:
        label = school_key(value)
        if label in {'school_education', 'school education', 'school', '中小学'}:
            stages.add('school')
        if label in {'higher_education', 'higher education', 'higher', '高等教育'}:
            stages.add('higher')
        higher = {key for key, pattern in HIGHER_STAGES.items() if re.search(pattern, label)}
        if re.search(r'\bfoundation year\b', label) and 'higher' not in stages:
            higher.discard('foundation')
        if higher:
            if 'postgraduate' in higher and re.search(r'\bgraduate diploma\b', label):
                higher.discard('diploma')
            stages.update({'higher', *higher})
            continue
        stages.update(key for key, pattern in SCHOOL_STAGES.items() if re.search(pattern, label))
        grades = re.findall(r'\b(?:year|grade)\s*([1-9]|1[0-2])\b', label)
        if re.fullmatch(r'[1-9]|1[0-2]', label):
            grades = [label]
        stages.update('primary' if int(grade) <= 6 else 'secondary' for grade in grades)
    if stages.intersection(SCHOOL_STAGES):
        stages.add('school')
    return tuple(stage for stage in STAGE_ORDER if stage in stages)


def _read(conn, present, table, *, where=None):
    if table not in present:
        return []
    query = f'SELECT * FROM {table}'
    if where:
        query += ' WHERE ' + where
    cursor = conn.execute(query)
    keys = tuple(column[0] for column in cursor.description)
    return [dict(zip(keys, row)) for row in cursor]


def _group(rows, key):
    result = defaultdict(list)
    for row in rows:
        result[row.get(key)].append(row)
    return result


def _fact(metric, student_id, source_id, date, *, school='', stages=(), status='', href='', issue=''):
    school = str(school or '').strip()
    return {
        'metric': metric, 'student_id': student_id, 'source_id': str(source_id),
        'date': date or '', 'school': school, 'school_key': school_key(school),
        'stages': stages, 'status': status, 'href': href, 'issue': issue, 'countable': bool(date),
    }


def _student_href(student_id):
    return '/students/' + quote(student_id, safe='')


def _initial_cycle(student, cycles):
    candidates = [cycle for cycle in cycles if cycle.get('cycle_type') == 'initial']
    source_token = student.get('source_token')
    if source_token:
        matched = [cycle for cycle in candidates if cycle.get('parent_form_token') == source_token]
        if len(matched) == 1:
            return matched[0]
    created_at = student.get('created_date')
    opened_at_intake = [cycle for cycle in candidates if created_at and cycle.get('opened_at') == created_at]
    return opened_at_intake[0] if len(opened_at_intake) == 1 else None


def _application_stages(application, segments):
    return education_stages(
        'higher_education', application.get('course_type'),
        *(segment.get('course_type') for segment in segments),
    )


def _audit_time(value):
    text = str(value or '')
    if text.endswith(('Z', 'z')):
        text = text[:-1] + '+00:00'
    try:
        stamp = datetime.fromisoformat(text)
    except ValueError:
        return None
    return stamp if stamp.tzinfo is not None else None


def _signed_school_stage(student, initial, grade_changes):
    created = _audit_time(student.get('created_date'))
    updated = _audit_time(student.get('updated_at'))
    # Creation opens the owner's initial cycle with the same timestamp. Verify
    # that origin and either an untouched profile or a continuous grade-change
    # chain ending at today's value.
    if not created or not updated or _audit_time(initial.get('opened_at')) != created:
        return ()
    grade = school_key(student.get('applying_year_level'))
    if created == updated and not grade_changes:
        return tuple(stage for stage in education_stages(grade) if stage in SCHOOL_STAGES)

    chronology = [(_audit_time(row.get('changed_at')), row['id'], row) for row in grade_changes]
    if not chronology or any(stamp is None or not created < stamp <= updated for stamp, _, _ in chronology):
        return ()
    changes = [row for _, _, row in sorted(chronology)]
    before = [school_key(row.get('old_value')) for row in changes]
    after = [school_key(row.get('new_value')) for row in changes]
    if before[1:] != after[:-1] or after[-1] != grade:
        return ()
    return tuple(stage for stage in education_stages(before[0]) if stage in SCHOOL_STAGES)


def _signed(students, cycles_by_student, grade_changes):
    for student_id, student in students.items():
        when = business_date_iso(student.get('created_date'))
        initial = _initial_cycle(student, cycles_by_student[student_id])
        stages = ()
        issue = '进档时的申请学段待核实'
        if initial is not None and initial.get('education_stream') == 'higher_education':
            stages = ('higher',)
            issue = '进档时的具体高等教育课程待核实'
        elif initial is not None and initial.get('education_stream') == 'school_education':
            details = _signed_school_stage(student, initial, grade_changes[student_id]) if grade_changes is not None else ()
            stages = ('school', *details)
            if details:
                issue = ''
        yield _fact('signed', student_id, student_id, when, stages=stages, status='已进档',
                    href=_student_href(student_id), issue=issue if when else '进档日期待核实')


def _latest_offer_states(events, event_states, cycles):
    states_by_event = _group(event_states, 'offer_received_event_id')
    latest_states = {}
    for event in events:
        cycle = cycles.get(event.get('application_cycle_id'), {})
        offer_id = event.get('higher_education_offer_id')
        if not offer_id or not cycle or cycle.get('student_id') != event.get('student_id'):
            continue
        states = states_by_event[event['id']]
        if states:
            latest = max(states, key=lambda row: (row.get('occurred_at') or '', row['id']))
            latest_states[offer_id] = (event['application_cycle_id'], latest['state'])
    return latest_states


def _university(students, cycles, apps, providers, offers, segments_by_app, latest_states):
    for offer in offers:
        if offer.get('status') == 'Received' or (
            offer.get('status') != 'Accepted' and not offer.get('accepted_at')
        ):
            continue
        app = apps.get(offer.get('application_id'))
        cycle = cycles.get(offer.get('application_cycle_id'))
        if not app or not cycle or app.get('application_cycle_id') != cycle['id']:
            continue
        student_id = str(cycle.get('student_id') or '')
        if student_id not in students or cycle.get('education_stream') not in (None, 'higher_education'):
            continue
        provider = providers.get(app.get('provider_id'), {})
        if provider.get('provider_type') not in (None, 'University'):
            continue
        event_cycle, state = latest_states.get(offer['id'], (None, ''))
        state = state if event_cycle == cycle['id'] else ''
        if state == 'INVALID_RECORD':
            continue
        date = business_date_iso(offer.get('accepted_at'))
        school = provider.get('provider_name') or ''
        segments = segments_by_app[app['id']]
        record = _fact(
            'university', student_id, offer['id'], date, school=school,
            stages=_application_stages(app, segments),
            status=OFFER_STATUS.get(state, OFFER_STATUS.get(offer.get('status'), '已接受')),
            href=f"/higher-education?report_offer_id={offer['id']}#higher-education-offer-{offer['id']}",
            issue='Offer 接受日期待核实' if not date else '录取学校待核实' if not school else '',
        )
        record['label'] = ' · '.join(
            str(segment.get('course_name') or segment.get('course_type') or '')
            for segment in sorted(segments, key=lambda row: (row.get('segment_order') or 0, row['id']))
        ) or app.get('course_name') or ''
        yield record


def _coe_record(row, confirmations, cycles, rows_by_id, linked_stages, docs_by_path):
    student_id = str(row.get('student_id') or '')
    cycle_id = row.get('application_cycle_id')
    cycle = cycles.get(cycle_id)
    if cycle_id is not None and (cycle is None or str(cycle.get('student_id') or '') != student_id):
        return _fact('coe', student_id, row['id'], '', issue='CoE 申请周期归属待核实',
                     href=_student_href(student_id) + '?tab=coe')

    docs = docs_by_path.get((student_id, row.get('file_path')), ())
    doc = max(docs, key=lambda item: item['id'], default={})
    if str(doc.get('void_reason') or '').startswith('[school-material-correction] '):
        return None
    valid_confirmations = [item for item in confirmations
                           if item.get('application_cycle_id') == cycle_id
                           and item.get('status') in {'confirmed', 'cancelled'}]
    dates = {business_date_iso(item.get('issued_date')) for item in valid_confirmations}
    dates.add(business_date_iso(row.get('coe_issued_date')))
    dates.discard(None)
    # These are the first schemas with an explicit signing/issuance field.
    # Upload, review, creation, and course commencement are different events.
    date = next(iter(dates)) if len(dates) == 1 else None
    school = row.get('school_name') or row.get('coe_provider') or ''
    stages = education_stages(
        (cycle or {}).get('education_stream'), row.get('coe_course_level'),
        row.get('coe_course'), row.get('letter_year_level'), *linked_stages,
    )
    successor = rows_by_id.get(row.get('superseded_by_coe_id'), {})
    if successor.get('student_id') == row.get('student_id') and successor.get('application_cycle_id') == cycle_id and successor:
        status = '已换发'
    elif (doc.get('document_status') == 'voided' or valid_confirmations
          and all(item.get('status') == 'cancelled' for item in valid_confirmations)):
        status = '已作废'
    else:
        status = '已签发' if date else '待核实'
    issue = ''
    if len(dates) > 1:
        issue = 'CoE 签发日期互相冲突，待核实'
    elif not date:
        issue = 'CoE 签发日期待核实'
    elif not school:
        issue = 'CoE 签发学校待核实'
    elif not stages or stages == ('school',):
        issue = 'CoE 课程学段待核实'
    return _fact('coe', student_id, row['id'], date, school=school, stages=stages, status=status,
                 href=_student_href(student_id) + '?tab=coe', issue=issue)


def _coes(students, rows, confirmations_by_coe, cycles, he_links, apps, segments_by_app, documents):
    rows_by_id = {row['id']: row for row in rows}
    docs_by_path = defaultdict(list)
    for doc in documents:
        if doc.get('file_path') and str(doc.get('document_type') or '').upper() in {'COE', 'COE_CAAW'}:
            docs_by_path[(str(doc.get('student_id') or ''), doc.get('file_path'))].append(doc)
    records = defaultdict(list)
    for row in sorted(rows, key=lambda item: item['id']):
        if str(row.get('student_id') or '') not in students or str(row.get('document_kind') or '').upper() not in {'COE', 'COE_CAAW'}:
            continue
        linked_stages = ()
        link = he_links.get(row['id'], {})
        app = apps.get(link.get('application_id'))
        if app and app.get('application_cycle_id') == row.get('application_cycle_id'):
            segments = segments_by_app[app['id']]
            segment_id = link.get('package_segment_id')
            if segment_id is not None:
                segments = [segment for segment in segments if segment['id'] == segment_id]
            linked_stages = _application_stages(app, segments)
        record = _coe_record(row, confirmations_by_coe[row['id']], cycles, rows_by_id, linked_stages, docs_by_path)
        if record is None:
            continue
        # A shared exact file reference for one student is evidence of a duplicate.
        # Provider/course/start-date similarities alone could be a real reissue.
        key = (record['student_id'], row.get('application_cycle_id'), row.get('file_path') or row['id'])
        records[key].append(record)
    for duplicates in records.values():
        result = next((record for record in duplicates if record['countable']), duplicates[0])
        dates = {record['date'] for record in duplicates if record['countable']}
        if len(dates) > 1 or any('签发日期互相冲突' in record['issue'] for record in duplicates):
            result.update(date='', countable=False, issue='同一份 CoE 的签发日期互相冲突，待核实')
        elif len({record['school_key'] for record in duplicates if record['school_key']}) > 1:
            result.update(school='', school_key='', issue='同一份 CoE 的签发学校互相冲突，待核实')
        yield result


def load_student_metrics(conn, students):
    """Return intake, issue and acceptance facts for already authorized students."""
    if not students:
        return []
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    cycles = {row['id']: row for row in _read(conn, tables, 'application_cycles')}
    cycles_by_student = _group(cycles.values(), 'student_id')
    grade_changes = _group(
        _read(conn, tables, 'student_change_logs', where="field_name='applying_year_level'"),
        'student_id',
    ) if 'student_change_logs' in tables else None
    apps = {row['id']: row for row in _read(conn, tables, 'higher_education_applications')}
    segments_by_app = _group(_read(conn, tables, 'higher_education_package_segments'), 'application_id')
    providers = {row['id']: row for row in _read(conn, tables, 'higher_education_providers')}
    confirmations = _group(_read(conn, tables, 'transfer_coe_confirmations'), 'coe_oshc_id')
    he_links = {row['coe_oshc_id']: row for row in _read(conn, tables, 'higher_education_coe_links')}
    offer_states = _latest_offer_states(
        _read(conn, tables, 'offer_received_events'),
        _read(conn, tables, 'offer_received_event_state_events'),
        cycles,
    )
    return [
        *_signed(students, cycles_by_student, grade_changes),
        *_coes(students, _read(conn, tables, 'coe_oshc'), confirmations, cycles, he_links,
               apps, segments_by_app, _read(conn, tables, 'student_documents')),
        *_university(students, cycles, apps, providers, _read(conn, tables, 'higher_education_offers'),
                     segments_by_app, offer_states),
    ]
