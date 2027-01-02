"""Offline, administrator-approved fee adjustments. No automatic intake or HTTP route."""
import json

from revenue.fee_corrections import correct_service_fee
from revenue.historical_receipts import HistoricalReceiptService, blocks_repricing, fee_kind, reviews
from revenue.services import RevenueService
from revenue.visa_fee_policy import visa_subclass


def _require_admin(repo, actor):
    if not repo.connection.execute(
        "SELECT 1 FROM users u JOIN roles r ON u.role_id=r.id "
        "WHERE u.id=? AND r.name='Admin' AND u.is_active=1 AND u.deleted_at IS NULL", (actor,)
    ).fetchone():
        raise PermissionError('需要在职管理员审批')


def _authorize(repo, actor, student_id, cycle_id):
    _require_admin(repo, actor)
    return HistoricalReceiptService(repo, actor, 'Admin')._cycle(student_id, cycle_id)


def approve_parent_fee(repo, *, actor, student_id, cycle_id, parent_id, milestone, reason, applicant_name=None):
    labels = {'guardian-590': '590 陪读签证服务费', 'visitor-600': '600 旅游签证服务费'}
    if milestone not in labels or not reason.strip():
        raise ValueError('请明确家长签证服务和收费依据')
    c = repo.connection
    service = RevenueService(repo)
    key = f'approved-parent-fee:{cycle_id}:{milestone}'
    payload = dict(student_id=student_id, application_cycle_id=cycle_id, parent_id=parent_id,
                   milestone_code=milestone, net_cents=90000, reason=reason)
    if applicant_name is not None:
        from fields import non_parent_accompaniment_name
        applicant_name = non_parent_accompaniment_name({
            'requires_parent_accompaniment': '是', 'accompanying_person_relationship': '其他',
            'accompanying_person_passport_name': applicant_name,
        })
        if not applicant_name:
            raise ValueError('请核对已确认的护照拼音')
        payload['applicant_name'] = applicant_name

    def operation():
        parent = c.execute('SELECT * FROM parents WHERE id=? AND student_id=?', (parent_id, student_id)).fetchone()
        if not parent or not parent['passport_first_name'] or not parent['passport_last_name']:
            raise ValueError('家长归属或姓名不完整')
        name = applicant_name or f"{parent['passport_first_name']} {parent['passport_last_name']}"
        case = service.open_case(cycle_id, actor, key + ':case')
        active = c.execute("""SELECT milestone_code FROM revenue_fee_items
                     WHERE commercial_case_id=? AND status<>'cancelled'""", (case['id'],))
        if case['student_id'] != student_id or any(fee_kind(f[0]) == fee_kind(milestone) for f in active):
            raise ValueError('归属不符或已有同类收费')
        account = service.ensure_student_billing_account(student_id, actor, key + ':account', repo.now()[:10])
        item = dict(approved_parent_id=parent_id, application_cycle_id=cycle_id,
                    description=f'{name} · {labels[milestone]}', milestone_code=milestone,
                    net_cents=90000, gst_cents=0, reason=reason)
        fee, = service.create_fee_items(case['uid'], account['uid'], [item], actor, key + ':fee',
                                        'approved-parent-service')
        return dict(payload, uid=fee['uid'], snapshot_id=fee['rule_snapshot_id'])

    with repo.fee_write_transaction():
        _authorize(repo, actor, student_id, cycle_id)
        result = repo.command(idempotency_key=key, command_type='parent_service_fee_approved',
                              aggregate_type='fee_item', actor_user_id=actor, payload=payload, operation=operation)
        if not c.execute("""SELECT 1 FROM revenue_approved_parent_fees a JOIN revenue_fee_items f
                             ON a.fee_item_id=f.id WHERE f.uid=? AND a.parent_id=?""",
                         (result['uid'], parent_id)).fetchone():
            raise ValueError('家长收费审批回读失败')
        return result


def guardian_fee_backfill(repo, *, actor, reason, apply=False):
    """List or create missing 590 charges for first applications with a named parent."""
    _require_admin(repo, actor)
    if apply and not reason.strip():
        raise ValueError('请填写补建陪读收费依据')
    c = repo.connection
    roles = {'父亲': 'father', '母亲': 'mother'}
    results = []
    with repo.fee_write_transaction() if apply else repo.transaction():
        candidates = c.execute("""SELECT cy.id,cy.student_id,cy.status,s.form_data_json
            FROM application_cycles cy JOIN students s ON s.student_id=cy.student_id
            WHERE cy.cycle_type='initial' AND cy.status IN ('active','closed')
              AND s.deleted_at IS NULL
              AND CASE WHEN json_valid(s.form_data_json)
                  THEN json_extract(s.form_data_json,'$.requires_parent_accompaniment')='是' ELSE 0 END
            ORDER BY cy.id""").fetchall()
        for cycle in candidates:
            cycle_id, student_id, status = cycle[:3]
            result = {'cycle_id': cycle_id, 'student_id': student_id}
            results.append(result)
            try:
                _authorize(repo, actor, student_id, cycle_id)
            except ValueError:
                result['status'] = 'student_not_visible'
                continue
            case = c.execute('SELECT * FROM revenue_commercial_cases WHERE application_cycle_id=?',
                             (cycle_id,)).fetchone()
            prior = c.execute("""SELECT f.id FROM revenue_fee_items f
                JOIN revenue_commercial_cases cc ON cc.id=f.commercial_case_id
                WHERE cc.application_cycle_id=? AND f.status<>'cancelled'
                  AND f.milestone_code IN ('guardian-590','guardian-590-renewal')""",
                (cycle_id,)).fetchone()
            if prior or blocks_repricing(c, cycle_id, 'guardian_590'):
                result['status'] = 'existing_charge_or_history'
                continue
            prior_approval = c.execute("SELECT 1 FROM revenue_idempotency_receipts WHERE idempotency_key=?",
                                       (f'approved-parent-fee:{cycle_id}:guardian-590',)).fetchone()
            if prior_approval:
                result['status'] = 'prior_charge_needs_review'
                continue
            form = json.loads(cycle['form_data_json'])
            parents = c.execute("""SELECT id,passport_first_name,passport_last_name FROM parents
                WHERE student_id=? AND parent_type=?""",
                (student_id, roles.get(form.get('accompanying_person_relationship')))).fetchall()
            if len(parents) != 1 or not all(str(value or '').strip() for value in parents[0][1:]):
                result['status'] = 'parent_needs_review'
                continue
            parent = parents[0]
            name_parts = [' '.join(part.casefold().split()) for part in parent[1:]]
            names = {' '.join(name_parts), ' '.join(reversed(name_parts))}
            guardians = [dict(visa) for visa in c.execute("""SELECT * FROM visa_cases
                WHERE student_id=? AND application_cycle_id=? AND archived_at IS NULL""", (student_id, cycle_id))
                if visa_subclass(dict(visa)) == '590']
            if len(guardians) > 1 or any(
                ' '.join(str(visa.get('applicant_name') or visa.get('main_applicant') or '').casefold().split()) not in names
                for visa in guardians
            ):
                result['status'] = 'visa_owner_needs_review'
                continue
            result.update(status='eligible', parent_id=parent['id'], net_cents=90000)
            if apply:
                fee = approve_parent_fee(repo, actor=actor, student_id=student_id, cycle_id=cycle_id,
                                         parent_id=parent['id'], milestone='guardian-590', reason=reason)
                if status == 'closed' and case is None:
                    c.execute("""UPDATE revenue_commercial_cases SET status='closed',closed_at=?
                        WHERE application_cycle_id=? AND status='open'""", (repo.now(), cycle_id))
                result.update(status='created', fee_uid=fee['uid'])
    return results


def cancel_unpaid_client_fee(repo, *, actor, student_id, cycle_id, fee_uid, milestone,
                             expected_cents, reason):
    """Cancel an identified, unbilled charge after checking for financial activity."""
    reason = str(reason or '').strip()
    if not fee_uid or not reason or type(expected_cents) is not int or expected_cents <= 0:
        raise ValueError('请提供收费项目、取消金额和依据')
    c = repo.connection
    payload = dict(student_id=student_id, cycle_id=cycle_id, fee_uid=fee_uid,
                   milestone=milestone, expected_cents=expected_cents, reason=reason)

    def operation():
        fee = c.execute('''SELECT f.id FROM revenue_fee_items f
            JOIN revenue_commercial_cases cc ON cc.id=f.commercial_case_id
            WHERE f.uid=? AND f.student_id=? AND cc.student_id=? AND cc.application_cycle_id=?
              AND f.milestone_code=? AND f.net_cents=? AND f.currency_code='AUD'
              AND f.gst_cents=0 AND f.status='unbilled' ''',
            (fee_uid, student_id, student_id, cycle_id, milestone, expected_cents)).fetchone()
        if not fee:
            raise ValueError('收费归属、金额或状态已变化，请重新核对')
        fee_id = fee['id']
        if c.execute('''SELECT 1 FROM revenue_invoice_lines WHERE source_kind='fee_item' AND source_uid=?
            UNION ALL SELECT 1 FROM revenue_client_payment_allocations WHERE fee_item_id=?
            UNION ALL SELECT 1 FROM revenue_discount_allocations WHERE fee_item_id=?
            UNION ALL SELECT 1 FROM revenue_receipt_snapshots WHERE fee_item_id=?
            UNION ALL SELECT 1 FROM revenue_visa_receipt_snapshots WHERE fee_item_id=?''',
            (fee_uid, fee_id, fee_id, fee_id, fee_id)).fetchone():
            raise ValueError('该收费已有发票、收款、折扣或收据，请人工核对')
        if any(row['status'] != 'cancelled' and row['service_kind'] == fee_kind(milestone)
               for row in reviews(c, cycle_id)):
            raise ValueError('该收费已有同类历史收款待核对，请人工核对')
        c.execute("UPDATE revenue_fee_items SET status='cancelled' WHERE id=?", (fee_id,))
        return dict(payload, uid=fee_uid, status='cancelled')

    with repo.fee_write_transaction():
        _authorize(repo, actor, student_id, cycle_id)
        return repo.command(idempotency_key='approved-client-fee-cancel:' + fee_uid,
                            command_type='approved_client_fee_cancelled', aggregate_type='fee_item',
                            payload=payload, actor_user_id=actor, operation=operation)


def correct_university_visa_fee(repo, *, actor, student_id, cycle_id, fee_uid, reason):
    """Reclassify the single unpaid base fee; leave signed files and original snapshot intact."""
    key = f'approved-student-visa:{cycle_id}'
    payload = dict(student_id=student_id, application_cycle_id=cycle_id, uid=fee_uid, reason=reason)
    c = repo.connection

    def operation():
        fees = c.execute("""SELECT f.* FROM revenue_fee_items f JOIN revenue_commercial_cases cc
            ON cc.id=f.commercial_case_id WHERE cc.application_cycle_id=? AND f.status<>'cancelled'""",
            (cycle_id,)).fetchall()
        if (len(fees) != 1 or fees[0]['uid'] != fee_uid or fees[0]['status'] != 'unbilled'
                or fees[0]['milestone_code'] != 'k12-new' or c.execute(
                    'SELECT 1 FROM revenue_client_payment_allocations WHERE fee_item_id=?',
                    (fees[0]['id'],)).fetchone() or c.execute("""SELECT 1 FROM revenue_historical_receipts
                    WHERE application_cycle_id=? AND status<>'cancelled'""", (cycle_id,)).fetchone()):
            raise ValueError('原收费或收款记录已变化')
        correction = correct_service_fee(repo, fee_item_uid=fee_uid, student_id=student_id,
            expected_base_cents=240000, new_base_cents=90000, hide_base_balances=False,
            actor_user_id=actor, reason=reason, idempotency_key=key + ':amount')
        c.execute("""UPDATE revenue_fee_items SET description='学生签证申请服务费',
                     milestone_code='approved-student-visa' WHERE uid=?""", (fee_uid,))
        return dict(payload, before=correction['before'],
                    after=repo.require_by_uid('revenue_fee_items', fee_uid))

    with repo.fee_write_transaction():
        cycle = _authorize(repo, actor, student_id, cycle_id)
        if cycle['education_stream'] != 'higher_education':
            raise ValueError('仅适用于已核实的高等教育周期')
        return repo.command(idempotency_key=key, command_type='university_visa_fee_corrected',
                            aggregate_type='fee_item', actor_user_id=actor, payload=payload, operation=operation)
