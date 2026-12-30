"""Offline, administrator-approved fee adjustments. No automatic intake or HTTP route."""
from revenue.fee_corrections import correct_service_fee
from revenue.historical_receipts import HistoricalReceiptService, fee_kind, reviews
from revenue.services import RevenueService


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
