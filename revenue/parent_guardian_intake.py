"""Create the independent 590 receivable for an identified parent, without payment."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import logging
import sqlite3

from fields import non_parent_accompaniment_name
from revenue.operational_integration import _active_after_cutover, process_revenue_visa_change
from revenue.repository import RevenueRepository
from revenue.visa_fee_policy import visa_subclass


_LOG = logging.getLogger(__name__)
_RELATIONSHIPS = {'父亲': 'father', '母亲': 'mother'}
_VISA_TYPE = '590 Guardian Visa'


class _GuardianFeeUnavailable(ValueError):
    pass


def _key(token):
    return 'parent-guardian-confirmation:' + hashlib.sha256(token.encode()).hexdigest()


def _fee_key(cycle):
    return f'parent-guardian-fee:{cycle}'


def _name(value):
    return ' '.join(str(value or '').casefold().split())


@contextmanager
def _intake_transaction(connection, student_id):
    # A financial integration error cannot undo a submitted form or a signed
    # Transfer. Roll back all writes from this optional operation together.
    try:
        with RevenueRepository(connection).transaction():
            yield
    except (sqlite3.DatabaseError, ValueError, LookupError) as exc:
        _LOG.warning('Guardian intake finance unavailable for student %s (%s)',
                     student_id, type(exc).__name__)


def _intent(connection, student_id, token):
    link = connection.execute("""
        SELECT created_by, submitted_at, intake_type FROM parent_form_tokens
        WHERE token=? AND student_id=? AND invalidated_at IS NULL
    """, (token, student_id)).fetchone()
    if not link or not link[0] or not link[1]:
        return None
    if not connection.execute("SELECT 1 FROM users WHERE id=?", (link[0],)).fetchone():
        return None
    student = connection.execute("""
        SELECT form_data_json, passport_first_name, passport_last_name
        FROM students WHERE student_id=?
    """, (student_id,)).fetchone()
    if not student:
        return None
    form = json.loads(student[0] or '{}')
    relationship = form.get('accompanying_person_relationship')
    role = _RELATIONSHIPS.get(relationship)
    if form.get('requires_parent_accompaniment') != '是':
        return None
    if role:
        parents = connection.execute("""
            SELECT passport_first_name, passport_last_name FROM parents
            WHERE student_id=? AND parent_type=?
        """, (student_id, role)).fetchall()
        if len(parents) != 1:
            return None
        first, last = (' '.join(str(part or '').split()) for part in parents[0])
        if not first or not last or any(
            _name(part) != _name(form.get(f'{role}_passport_{field}_name'))
            for part, field in ((first, 'first'), (last, 'last'))
        ):
            return None
        name = f'{first} {last}'
        aliases = {_name(name), _name(f'{last} {first}')}
    else:
        name = non_parent_accompaniment_name(form)
        if not name:
            return None
        aliases = {_name(name)}
        parts = name.split()
        if len(parts) == 2:
            aliases.add(_name(f'{parts[1]} {parts[0]}'))
    child = {_name(f'{student[1]} {student[2]}'), _name(f'{student[2]} {student[1]}')}
    if aliases & child:
        return None
    return {
        'actor': int(link[0]), 'submitted_at': str(link[1]), 'intake_type': link[2],
        'token_digest': hashlib.sha256(token.encode()).hexdigest(),
        'relationship': relationship, 'name': name,
        'aliases': aliases,
        'name_digest': hashlib.sha256(_name(name).encode()).hexdigest(),
    }


def _eligible(connection, occurred_at):
    columns = {row[1] for row in connection.execute('PRAGMA table_info(parent_form_tokens)')}
    return (
        {'token', 'student_id', 'created_by', 'submitted_at', 'intake_type', 'invalidated_at'} <= columns
        and _active_after_cutover(connection, occurred_at)
    )


def record_parent_guardian_intake(connection, student_id, token, *, occurred_at, actor_user_id=None):
    """Only a server-authorized staff save may confirm this optional fee."""
    if actor_user_id is None or not _eligible(connection, occurred_at):
        return
    with _intake_transaction(connection, student_id):
        return _record_submission(connection, student_id, token, occurred_at, actor_user_id)


def record_submitted_parent_guardian_intake(connection, student_id, token, *, occurred_at):
    """Use only a persisted, submitted staff-issued form as the fee authority.

    No parent-supplied actor or price is accepted. The optional finance hook
    cannot undo the authoritative submission if data or finance is unavailable.
    """
    if not token or not _eligible(connection, occurred_at):
        return
    with _intake_transaction(connection, student_id):
        intent = _intent(connection, student_id, token)
        if intent:
            return _record_submission(connection, student_id, token, occurred_at, intent['actor'])


def confirm_guardian_fee_on_profile_save(connection, student_id, actor_user_id, *, occurred_at):
    row = connection.execute('SELECT form_data_json FROM students WHERE student_id=?', (student_id,)).fetchone()
    form = json.loads(row[0] or '{}') if row else {}
    if form.get('requires_parent_accompaniment') != '是':
        return ''
    if not _eligible(connection, occurred_at):
        return ' 陪读收费尚未生成，请核对财务模块及申请周期。'
    cycles = connection.execute("""SELECT id,parent_form_token FROM application_cycles
        WHERE student_id=? AND status='active'""", (student_id,)).fetchall()
    if len(cycles) != 1:
        return ' 陪读收费尚未生成，请先确认唯一的在办申请周期。'
    cycle_id, token = cycles[0]
    if not token and connection.execute("SELECT 1 FROM sqlite_master WHERE name='transfer_source_authorities'").fetchone():
        source = connection.execute("""SELECT parent_form_token FROM transfer_source_authorities
            WHERE application_cycle_id=? AND student_id=? AND lifecycle_state='consumed'""",
            (cycle_id, student_id)).fetchone()
        token = source[0] if source else None
    name = non_parent_accompaniment_name(form) if not token else ''
    manual_profile = connection.execute(
        "SELECT passport_first_name,passport_last_name FROM students WHERE student_id=? AND source_token='manual'",
        (student_id,)).fetchone() if name else None
    if manual_profile:
        from prior_materials import pending_transfer_engagement
        if pending_transfer_engagement(connection, student_id, cycle_id):
            return ' 陪读资料已保存，收费将在正式转学周期建立后核对。'
        first, last = manual_profile
        child_names = {_name(f'{first} {last}'), _name(f'{last} {first}')}
        aliases = {_name(name)}
        parts = name.split()
        if len(parts) == 2:
            aliases.add(_name(f'{parts[1]} {parts[0]}'))
        if not aliases & child_names:
            with _intake_transaction(connection, student_id):
                identity = f'staff-confirmed-profile:{student_id}:{cycle_id}'
                result = _ensure_fee(connection, student_id, cycle_id, {
                    'actor': int(actor_user_id), 'name': name, 'aliases': aliases,
                    'token_digest': hashlib.sha256(identity.encode()).hexdigest(),
                    'name_digest': hashlib.sha256(_name(name).encode()).hexdigest(),
                }, occurred_at)
                if result:
                    return ' 陪读人 A$900 收费已生成或已存在。'
        return ' 陪读收费尚未生成，请核对陪读关系、护照姓名及当前周期。'
    if not token:
        return ' 陪读收费尚未生成，请先核对已提交的信息表与当前周期关联。'
    if not _intent(connection, student_id, token):
        return ' 陪读收费尚未生成，请补全并核对陪读人与学生的关系及护照姓名。'
    result = record_parent_guardian_intake(connection, student_id, token,
        occurred_at=occurred_at, actor_user_id=actor_user_id)
    if result and result.get('aggregate_uid', '').startswith('cycle:'):
        return ' 陪读资料已确认，A$900 收费将在正式转学周期建立后生成。'
    if result:
        return ' 陪读人 A$900 收费已生成或已存在。'
    return ' 陪读收费尚未生成，请核对财务规则及已有陪读签证记录。'


def _record_submission(connection, student_id, token, occurred_at, actor_user_id):
    from student_category import category_for_student
    if category_for_student(connection, student_id) in {"review", "local"}:
        return
    intent = _intent(connection, student_id, token)
    if not intent:
        return
    actor = connection.execute('SELECT id FROM users WHERE id=?', (actor_user_id,)).fetchone()
    if not actor:
        raise ValueError('Confirmed staff is missing')
    intent['actor'] = int(actor_user_id)
    cycle = connection.execute("""
        SELECT id, cycle_type FROM application_cycles
        WHERE student_id=? AND parent_form_token=? AND status='active'
    """, (student_id, token)).fetchone()
    if not cycle and connection.execute("SELECT 1 FROM sqlite_master WHERE name='transfer_source_authorities'").fetchone():
        cycle = connection.execute("""SELECT c.id,c.cycle_type FROM application_cycles c
            JOIN transfer_source_authorities a ON a.application_cycle_id=c.id
            WHERE c.student_id=? AND c.status='active' AND c.cycle_type='transfer'
              AND a.student_id=c.student_id AND a.parent_form_token=? AND a.lifecycle_state='consumed'""",
            (student_id, token)).fetchone()
    if not cycle:
        return
    if intent['intake_type'] == 'new_student_transfer' and cycle[1] != 'transfer':
        # A fee on the temporary initial cycle would block its transfer takeover.
        repo = RevenueRepository(connection, now=lambda: occurred_at)
        payload = {
            'student_id': student_id, 'initial_cycle_id': cycle[0],
            'relationship': intent['relationship'], 'name_digest': intent['name_digest'],
            'confirmed_by': int(actor_user_id),
        }
        previous = connection.execute("""SELECT id,result_json FROM revenue_idempotency_receipts
            WHERE idempotency_key LIKE ? AND command_type='parent_guardian_intake_deferred'
            ORDER BY id DESC LIMIT 1""", (_key(token) + ':%',)).fetchone()
        if previous:
            prior_result = json.loads(previous[1])
            if all(prior_result.get(field) == value for field, value in payload.items()):
                return prior_result
        confirmation_key = _key(token) + ':' + hashlib.sha256(
            json.dumps([payload, occurred_at, previous[0] if previous else None], sort_keys=True).encode()
        ).hexdigest()
        return repo.command(
            idempotency_key=confirmation_key, command_type='parent_guardian_intake_deferred',
            aggregate_type='application_cycle', payload=payload, actor_user_id=intent['actor'],
            operation=lambda: {'aggregate_uid': f'cycle:{cycle[0]}', **payload},
        )
        return
    return _ensure_fee(connection, student_id, cycle[0], intent, occurred_at)


def complete_deferred_guardian_fee(connection, student_id, cycle_id, token, *, occurred_at):
    if not token or not _eligible(connection, occurred_at):
        return
    with _intake_transaction(connection, student_id):
        return _complete_deferred(connection, student_id, cycle_id, token, occurred_at)


def _complete_deferred(connection, student_id, cycle_id, token, occurred_at):
    queued = connection.execute("""
        SELECT result_json FROM revenue_idempotency_receipts
        WHERE idempotency_key LIKE ? AND command_type='parent_guardian_intake_deferred'
        ORDER BY id DESC LIMIT 1
    """, (_key(token) + ':%',)).fetchone()
    if not queued:
        return
    evidence = json.loads(queued[0])
    if not evidence.get('confirmed_by'):
        return
    intent = _intent(connection, student_id, token)
    if (not intent or evidence['student_id'] != student_id
            or intent['intake_type'] != 'new_student_transfer'
            or any(evidence[field] != intent[field] for field in ('relationship', 'name_digest'))):
        return
    scope = connection.execute("""
        SELECT 1 FROM application_cycles c
        JOIN transfer_source_authorities a ON a.application_cycle_id=c.id
        WHERE c.id=? AND c.student_id=? AND c.cycle_type='transfer' AND c.status='active'
          AND a.student_id=c.student_id AND a.parent_form_token=? AND a.lifecycle_state='consumed'
    """, (cycle_id, student_id, token)).fetchone()
    if scope:
        intent['actor'] = int(evidence['confirmed_by'])
        return _ensure_fee(connection, student_id, cycle_id, intent, occurred_at)


def _ensure_fee(connection, student_id, cycle, intent, occurred_at):
    from student_category import category_for_student
    if category_for_student(connection, student_id, cycle) in {"review", "local"}:
        return
    repo = RevenueRepository(connection, now=lambda: occurred_at)
    key = _fee_key(cycle)

    def create():
        guardians = [
            dict(row) for row in connection.execute("""
                SELECT * FROM visa_cases
                WHERE student_id=? AND application_cycle_id=? AND archived_at IS NULL
            """, (student_id, cycle)) if visa_subclass(dict(row)) == '590'
        ]
        if guardians:
            if len(guardians) != 1 or _name(guardians[0]['applicant_name']) not in intent['aliases']:
                raise _GuardianFeeUnavailable('existing guardian case has different or ambiguous applicant')
            visa_id = guardians[0]['id']
        else:
            # A submitted parent form authorizes the receivable, not a Visa Case.
            item, rule_uid, case, cycle_fact = _guardian_fee_item(
                connection, student_id, cycle, intent, occurred_at)
            from revenue.services import RevenueService
            service = RevenueService(repo)
            account = service.ensure_student_billing_account(
                student_id, intent['actor'], f'revenue-billing-account:{student_id}',
                cycle_fact.version[:10])
            items = service.create_fee_items(case['uid'], account['uid'], [item], intent['actor'],
                f'revenue-fee:guardian-intake:{cycle}', rule_uid)
            result = {'fee_items': items}
            visa_id = None
        if guardians:
            result = process_revenue_visa_change(connection, visa_id, intent['actor'], occurred_at) or {}
        items = result.get('fee_items', [])
        if (len(items) != 1 or items[0]['net_cents'] != 90000
                or items[0]['currency_code'] != 'AUD'):
            raise _GuardianFeeUnavailable('authoritative A$900 fee unavailable')
        return {
            'aggregate_uid': items[0]['uid'], 'student_id': student_id, 'visa_case_id': visa_id,
            'created_draft': False, 'awaiting_case_confirmation': visa_id is None,
            'applicant_digests': sorted(hashlib.sha256(v.encode()).hexdigest() for v in intent['aliases']),
        }

    try:
        with repo.fee_write_transaction():
            # A cycle can have just one automatic guardian intake. Replays use
            # the recorded outcome even if the profile was subsequently edited.
            previous = connection.execute("""
                SELECT result_json FROM revenue_idempotency_receipts
                WHERE idempotency_key=? AND command_type='parent_guardian_fee_created'
            """, (key,)).fetchone()
            if previous:
                return json.loads(previous[0])
            return repo.command(
                idempotency_key=key, command_type='parent_guardian_fee_created',
                aggregate_type='fee_item', payload={'student_id': student_id, 'cycle_id': cycle},
                actor_user_id=intent['actor'], operation=create,
            )
    except _GuardianFeeUnavailable as exc:
        _LOG.warning('Parent guardian fee deferred for cycle %s: %s', cycle, exc)


def automatic_guardian_draft(connection, student_id, cycle_id, applicant_name):
    """Reuse the intake draft when staff starts work on the same 590 applicant."""
    if cycle_id is None or not connection.execute("""
        SELECT 1 FROM sqlite_master WHERE type='table' AND name='revenue_idempotency_receipts'
    """).fetchone():
        return None
    row = connection.execute("""
        SELECT v.id, v.applicant_name, json_extract(r.result_json,'$.applicant_digests')
        FROM revenue_idempotency_receipts r
        JOIN visa_cases v ON v.id=json_extract(r.result_json,'$.visa_case_id')
        WHERE r.idempotency_key=? AND r.command_type='parent_guardian_fee_created'
          AND json_extract(r.result_json,'$.created_draft')=1
          AND v.student_id=? AND v.application_cycle_id=? AND v.archived_at IS NULL
          AND v.status='Draft' AND v.application_type='New Application'
    """, (_fee_key(cycle_id), student_id, cycle_id)).fetchone()
    if row:
        recorded = set(json.loads(row[2] or '[]'))
        current = hashlib.sha256(_name(row[1]).encode()).hexdigest()
        entered = hashlib.sha256(_name(applicant_name).encode()).hexdigest()
        if entered == current or (current in recorded and entered in recorded):
            return row[0]
    return None


def _cycle_token(connection, student_id, cycle_id):
    cycle = connection.execute('SELECT parent_form_token FROM application_cycles WHERE id=? AND student_id=?',
                               (cycle_id, student_id)).fetchone()
    token = cycle[0] if cycle else None
    if not token and connection.execute("SELECT 1 FROM sqlite_master WHERE name='transfer_source_authorities'").fetchone():
        row = connection.execute("""SELECT parent_form_token FROM transfer_source_authorities
            WHERE application_cycle_id=? AND student_id=? AND lifecycle_state='consumed'""",
            (cycle_id, student_id)).fetchone()
        token = row[0] if row else None
    return token


def _guardian_fee_item(connection, student_id, cycle_id, intent, occurred_at):
    from revenue.operational_integration import _actor_role
    from revenue.operational_orchestrator import RevenueOperationalOrchestrator
    from revenue.visa_fee_policy import resolve_visa_fee
    orchestrator = RevenueOperationalOrchestrator(connection, intent['actor'],
        _actor_role(connection, intent['actor']), trusted_authoritative_event=True)
    cycle = orchestrator.facts.cycle(cycle_id)
    if cycle.student_id != student_id or cycle.status != 'active':
        raise _GuardianFeeUnavailable('guardian intake requires its active Student cycle')
    case = orchestrator._case_for_cycle(cycle_id)
    contracts = orchestrator._active_fully_executed_contracts(cycle_id)
    if len(contracts) > 1:
        raise _GuardianFeeUnavailable('ambiguous engagement contract')
    engagement = str(contracts[0]['contract_date'] or contracts[0]['fully_executed_at'] or cycle.version)[:10] if contracts else str(occurred_at or cycle.version)[:10]
    visa = {'visa_subclass':'590', 'case_type':_VISA_TYPE, 'application_type':'New Application'}
    facts = orchestrator._client_fee_facts_for_visa(cycle, case, visa)
    rule = resolve_visa_fee(orchestrator.client_fee_rules, facts, visa, contracts, student_id, engagement)
    if rule.net_cents != 90000 or rule.milestone_code != 'guardian-590':
        raise _GuardianFeeUnavailable('active guardian pricing conflicts with approved A$900')
    item = {**rule.snapshot(), 'milestone_code':rule.milestone_code,
        'description': f"{intent['name']} · 590 陪读签证服务费 · 待确认创建案件",
        'net_cents':rule.net_cents, 'gst_cents':0, 'visa_case_id':None,
        'application_cycle_id':cycle_id,
        'parent_guardian_intake':{'token_digest':intent['token_digest'], 'name_digest':intent['name_digest']}}
    return item, rule.rule_uid, case, cycle


def validate_guardian_intake_item(connection, case, item, rule_uid):
    """Validate the same submitted authority and active rule before a Transfer fee write."""
    token = _cycle_token(connection, case['student_id'], case['application_cycle_id'])
    intent = _intent(connection, case['student_id'], token) if token else None
    if not intent:
        raise ValueError('Guardian intake source is unavailable; HOLD')
    expected, expected_rule, _, _ = _guardian_fee_item(connection, case['student_id'],
        case['application_cycle_id'], intent, item.get('source_engagement_date') or intent['submitted_at'])
    if rule_uid != expected_rule or item != expected:
        raise ValueError('Guardian intake fee conflicts with submitted parent or active DB pricing; HOLD')


def bind_guardian_intake_fee(connection, student_id, cycle_id, visa_case_id, applicant_name,
                            *, actor_user_id, occurred_at):
    """Append a staff-confirmed Case binding without rewriting an issued fee or snapshot.

    Call after the explicit staff Case INSERT, in the same transaction. Repeated
    confirmation reuses the binding; other applicants/cases cannot inherit it.
    """
    if (cycle_id is None or not _active_after_cutover(connection, occurred_at)
            or not connection.execute("SELECT 1 FROM sqlite_master WHERE name='revenue_idempotency_receipts'").fetchone()):
        return None
    prior = connection.execute("""SELECT result_json FROM revenue_idempotency_receipts
        WHERE idempotency_key=? AND command_type='parent_guardian_fee_created'""", (_fee_key(cycle_id),)).fetchone()
    if not prior:
        return None
    receipt = json.loads(prior[0])
    case = connection.execute('SELECT * FROM visa_cases WHERE id=?', (visa_case_id,)).fetchone()
    if (not case or case['student_id'] != student_id or case['application_cycle_id'] != cycle_id
            or case['archived_at'] or visa_subclass(dict(case)) != '590'
            or _name(case['applicant_name']) != _name(applicant_name)):
        raise ValueError('陪读收费与签证案件归属不一致，请核对。')
    # An intake receipt covers this identified parent's new application only.
    # Other parents and independently commissioned renewals keep their ordinary
    # case-specific pricing; they must not claim (or be blocked by) this receipt.
    from revenue.visa_fee_policy import visa_fee_facts
    facts = visa_fee_facts(dict(case), education_stream='', cycle_type='', existing_aaie=False)
    if facts.application_type != 'new' or facts.independent_service:
        return None
    binding = connection.execute("""SELECT result_json FROM revenue_idempotency_receipts
        WHERE idempotency_key=? AND command_type='parent_guardian_fee_bound'""",
        (f'parent-guardian-fee-binding:{cycle_id}',)).fetchone()
    same_bound_case = bool(binding and json.loads(binding[0]).get('visa_case_id') == visa_case_id)
    same_legacy_case = receipt.get('visa_case_id') == visa_case_id
    name_digest = hashlib.sha256(_name(applicant_name).encode()).hexdigest()
    if not (same_bound_case or same_legacy_case or name_digest in receipt.get('applicant_digests', [])):
        return None
    if receipt.get('visa_case_id') is not None:
        if receipt['visa_case_id'] != visa_case_id:
            raise ValueError('陪读收费已关联其他签证案件，请先核对已有案件。')
        return receipt
    repo = RevenueRepository(connection, now=lambda: occurred_at)
    with repo.fee_write_transaction():
        fee = connection.execute("""SELECT f.* FROM revenue_fee_items f
            JOIN revenue_commercial_cases c ON c.id=f.commercial_case_id
            WHERE f.uid=? AND f.student_id=? AND c.application_cycle_id=?""",
            (receipt['aggregate_uid'], student_id, cycle_id)).fetchone()
        if not fee or fee['status'] == 'cancelled' or (fee['net_cents'],fee['gst_cents'],fee['currency_code']) != (90000,0,'AUD'):
            raise ValueError('原陪读收费已变化，请先核对财务记录。')
        if not connection.execute('SELECT 1 FROM users WHERE id=?',(actor_user_id,)).fetchone():
            raise ValueError('Confirmed staff is missing')
        result = {'aggregate_uid':fee['uid'], 'student_id':student_id,
                  'application_cycle_id':cycle_id,'visa_case_id':visa_case_id,
                  'confirmed_by':actor_user_id, 'confirmed_at':occurred_at}
        existing = connection.execute("""SELECT result_json FROM revenue_idempotency_receipts
            WHERE idempotency_key=? AND command_type='parent_guardian_fee_bound'""",
            (f'parent-guardian-fee-binding:{cycle_id}',)).fetchone()
        if existing:
            old = json.loads(existing[0])
            if old['visa_case_id'] != visa_case_id or old['aggregate_uid'] != fee['uid']:
                raise ValueError('陪读收费已关联其他签证案件，请先核对已有案件。')
            return old
        name_digest = hashlib.sha256(_name(applicant_name).encode()).hexdigest()
        if name_digest not in receipt.get('applicant_digests', []):
            raise ValueError('陪读申请人与原收费记录不一致，请核对后再创建案件。')
        return repo.command(idempotency_key=f'parent-guardian-fee-binding:{cycle_id}',
            command_type='parent_guardian_fee_bound',aggregate_type='fee_item',
            payload={'fee_uid':fee['uid'],'student_id':student_id,'cycle_id':cycle_id,'visa_case_id':visa_case_id},
            actor_user_id=actor_user_id,operation=lambda:result)
