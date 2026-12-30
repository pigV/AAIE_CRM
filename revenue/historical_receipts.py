"""Audited historical collection review; never reprice using today's fee rules."""
from datetime import date
import json
import sqlite3
from contextlib import contextmanager
from revenue.repository import new_uid, canonical_json
from revenue.services import RevenueService
from revenue.operational_visibility import RevenueOperationalVisibility
from revenue.client_payments import CLIENT_PAYMENT_METHODS
from revenue.access_policy import HISTORICAL_RECEIPT_MANAGER_ROLES
TABLE = 'revenue_historical_receipts'
AMOUNT_CORRECTION = 'historical_collection_amount_corrected'
KINDS = {
    'client_service': '院校申请服务费', 'student_visa': '独立学生签证服务费',
    'guardian_590': '陪读签证服务费', 'visitor_600': '旅游签证申请服务费',
    'other_application': '其他申请服务费',
}


def service_label(record):
    name = record.get('service_subject')
    kind = record.get('service_kind')
    label = KINDS.get(kind, '服务费')
    if not name:
        return label
    if kind == 'guardian_590':
        return f'{name} 590 {label}'
    if kind == 'visitor_600':
        return f'{name}{label}'
    return name

def available(c):
    return c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (TABLE,)).fetchone() is not None

def supported_kinds(c):
    if any(col[1] == 'service_subject' for col in c.execute('PRAGMA table_info(revenue_historical_receipts)')):
        return KINDS
    return {k: KINDS[k] for k in ('client_service', 'student_visa')}


def effective_actual_cents_sql(alias):
    """Use the latest audited amount without rewriting the original receipt."""
    return f"""COALESCE((
        SELECT json_extract(correction.result_json,'$.actual_cents')
          FROM revenue_idempotency_receipts correction
         WHERE correction.aggregate_uid={alias}.uid
           AND correction.aggregate_type='historical_collection'
           AND correction.command_type='{AMOUNT_CORRECTION}'
         ORDER BY correction.id DESC LIMIT 1
    ), {alias}.actual_cents)"""


def reviews(c, cycle_id=None, student_id=None):
    if not available(c):
        return []
    where = []
    args = []
    if cycle_id is not None:
        where.append('application_cycle_id=?')
        args.append(cycle_id)
    if student_id:
        where.append('student_id=?')
        args.append(student_id)
    rows = c.execute(
        f"SELECT h.*, {effective_actual_cents_sql('h')} AS effective_actual_cents FROM {TABLE} h"
        + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY h.id DESC", args,
    )
    records = []
    for row in rows:
        record = dict(row)
        record["actual_cents"] = record.pop("effective_actual_cents")
        records.append(record)
    return records

def fee_kind(milestone):
    from revenue.visa_fee_policy import VISA_FEE_KINDS
    return VISA_FEE_KINDS.get(milestone, 'client_service')


def _service_components(c, receipt_uid):
    receipt = c.execute("""SELECT result_json FROM revenue_idempotency_receipts
        WHERE aggregate_uid=? AND aggregate_type='historical_collection'
          AND command_type='historical_collection_draft_corrected'
        ORDER BY id DESC LIMIT 1""", (receipt_uid,)).fetchone()
    if receipt is None:
        return {}
    return json.loads(receipt[0]).get('service_components') or {}


def blocks_repricing(c, cycle_id, kind, visa_case_id=None):
    if kind is None:
        return False
    # Explicit service-only corrections supersede both the base and a later
    # automatic visa fee. Unbound parent fees must be reconciled before repricing.
    if kind in ('client_service', 'student_visa', 'guardian_590', 'visitor_600'):
        if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='revenue_rule_snapshots'").fetchone():
            manual = c.execute('''SELECT f.milestone_code FROM revenue_fee_items f
                JOIN revenue_commercial_cases cc ON cc.id=f.commercial_case_id
                JOIN revenue_rule_snapshots s ON s.id=f.rule_snapshot_id
                WHERE cc.application_cycle_id=? AND f.status<>'cancelled'
                  AND (f.milestone_code='approved-student-visa'
                       OR s.source_rule_uid='approved-parent-service')''', (cycle_id,))
            for fee in manual:
                if fee_kind(fee[0]) == kind or (fee[0] == 'approved-student-visa' and kind == 'client_service'):
                    return True
    for record in reviews(c, cycle_id):
        if record['status'] == 'cancelled':
            continue
        if record['service_kind'] != kind:
            subject = record.get('service_subject')
            if subject:
                components = _service_components(c, record['uid'])
                if kind in components:
                    return True
                # Older corrected drafts may describe a joint payment in the
                # title. Hold pricing until its guardian component is reviewed.
                if (not components and kind == 'guardian_590'
                        and record['service_kind'] == 'client_service' and '陪读' in subject):
                    return True
            continue
        if kind != 'student_visa' or visa_case_id is None or record['visa_case_id'] is None or record['visa_case_id'] == visa_case_id:
            return True
    return False

def can_view_evidence(c, document_uid):
    if not available(c):
        return False
    rows = c.execute('SELECT h.student_id FROM revenue_historical_receipt_evidence e JOIN revenue_historical_receipts h ON h.id=e.historical_receipt_id JOIN revenue_documents d ON d.id=e.document_id WHERE d.uid=?', (document_uid,)).fetchall()
    return bool(rows) and all(RevenueOperationalVisibility(c).is_student_visible(r[0]) for r in rows)

def summary(r):
    if r['status'] == 'cancelled':
        return '已取消核对'
    if r['status'] == 'draft':
        return '已确认收款 · 资料待补（待核实）' if r['claimed_received'] else '收款待核实'
    if r.get('currency_code') == 'CNY' and r['settled_aud_cents'] is None:
        return '已收款（原币已核对）'
    if r['agreed_aud_cents'] is None or r['settled_aud_cents'] is None:
        return '已收款 · AUD 待核对'
    return '历史已收清' if r['settled_aud_cents'] >= r['agreed_aud_cents'] else '历史部分收款'

def list_summary(record):
    if record['status'] == 'cancelled':
        return '已取消'
    if record['status'] == 'draft':
        return '历史收款资料'
    if record['status'] == 'confirmed' and (
        record['agreed_aud_cents'] is None or record['settled_aud_cents'] is None
    ):
        return '历史已收款'
    return summary(record)


class HistoricalReceiptService:

    def __init__(self, repository, actor_user_id, actor_role, *, actor_has_revenue_access=False):
        self.repo = repository
        self.c = repository.connection
        self.actor = int(actor_user_id)
        self.role = actor_role
        self.actor_has_revenue_access = actor_has_revenue_access is True

    def _authorize(self, *, cancel=False):
        manager = self.role in HISTORICAL_RECEIPT_MANAGER_ROLES and self.actor_has_revenue_access and not cancel
        if self.role != 'Admin' and not manager:
            raise PermissionError('历史收款须由管理员或已授权经理核对')
        if not self.c.execute('SELECT 1 FROM users WHERE id=?', (self.actor,)).fetchone():
            raise PermissionError('操作人不存在')
        cols = {r[1] for r in self.c.execute('PRAGMA table_info(users)')}
        if {'role_id', 'is_active'} <= cols:
            not_deleted = " AND u.deleted_at IS NULL" if 'deleted_at' in cols else ''
            row = self.c.execute("SELECT r.name FROM users u JOIN roles r ON r.id=u.role_id WHERE u.id=? AND u.is_active=1" + not_deleted, (self.actor,)).fetchone()
            if row and row[0] != self.role:
                row = None
            if not row:
                raise PermissionError('操作人权限已变化')
        if manager:
            grant = self.c.execute("SELECT 1 FROM user_module_permissions WHERE user_id=? AND module_key='revenue_commission' AND can_access=1", (self.actor,)).fetchone()
            if not grant:
                raise PermissionError('收入与佣金权限已撤销')

    def _cycle(self, sid, cid):
        cy = self.c.execute('SELECT * FROM application_cycles WHERE id=?', (cid,)).fetchone()
        if not cy or cy['student_id'] != sid or (not RevenueOperationalVisibility(self.c).is_student_visible(sid)):
            raise ValueError('学生与周期不一致或已不可见')
        return cy

    def _row(self, uid):
        row = self.c.execute('SELECT * FROM ' + TABLE + ' WHERE uid=?', (uid,)).fetchone()
        if row is None:
            raise ValueError('历史核对记录不存在')
        self._cycle(row['student_id'], row['application_cycle_id'])
        return dict(row)

    @contextmanager
    def _transaction(self):
        if self.c.in_transaction:
            with self.repo.transaction():
                yield
        else:
            self.c.execute('BEGIN IMMEDIATE')
            try:
                yield
            except BaseException:
                self.c.rollback()
                raise
            else:
                self.c.commit()

    @staticmethod
    def _integer(v, name, zero=False):
        if v is None or v == '':
            return None
        if isinstance(v, bool) or not isinstance(v, int) or v < (0 if zero else 1) or (v > 10 ** 12):
            raise ValueError(name + '金额无效')
        return v

    def _validate(self, data):
        sid = str(data.get('student_id') or '').strip()
        try:
            cid = int(data['application_cycle_id'])
        except (KeyError, ValueError, TypeError):
            raise ValueError('请选择申请周期')
        self._cycle(sid, cid)
        kind = data.get('service_kind')
        if kind not in supported_kinds(self.c):
            raise ValueError('请选择收费类别')
        note = str(data.get('source_note') or '').strip()
        if not 10 <= len(note) <= 2000:
            raise ValueError('核对来源说明须为10至2000字')
        state = data.get('contract_state')
        if state not in {'documented', 'historical_missing', 'not_required'}:
            raise ValueError('请选择历史合同情况')
        claimed = data.get('claimed_received')
        if claimed not in (True, False, 0, 1):
            raise ValueError('请选择收款确认状态')
        currency = data.get('currency_code') or None
        if currency not in (None, 'AUD', 'CNY'):
            raise ValueError('仅支持AUD或CNY原币')
        paid = str(data.get('received_date') or '').strip() or None
        if paid:
            try:
                valid = date.fromisoformat(paid)
            except ValueError:
                raise ValueError('实际收款日期无效')
            if valid > date.fromisoformat(self.repo.now()[:10]):
                raise ValueError('收款日期不能在未来')
        visa = data.get('visa_case_id') or None
        if visa is not None:
            try:
                visa = int(visa)
            except (TypeError, ValueError):
                raise ValueError('签证案件无效')
            row = self.c.execute('SELECT * FROM visa_cases WHERE id=?', (visa,)).fetchone()
            if kind != 'student_visa' or not row or row['application_cycle_id'] != cid or ('student_id' in row.keys() and row['student_id'] != sid):
                raise ValueError('签证案件归属不一致')
        return dict(student_id=sid, application_cycle_id=cid, service_kind=kind, visa_case_id=visa, claimed_received=int(claimed), agreed_aud_cents=self._integer(data.get('agreed_aud_cents'), '历史议定', True), actual_cents=self._integer(data.get('actual_cents'), '实际到账'), currency_code=currency, settled_aud_cents=self._integer(data.get('settled_aud_cents'), '已结算AUD', True), received_date=paid, method_code=data.get('method_code') or None, contract_state=state, source_note=note)

    def save(self, data, key):
        self._authorize()
        payload = self._validate(data)
        if 'service_subject' in data:
            if payload['service_kind'] != 'other_application':
                raise ValueError('仅其他申请服务费可编辑收费名称')
            subject = str(data.get('service_subject') or '').strip()
            if len(subject) > 160:
                raise ValueError('收费名称不得超过160字')
            payload['service_subject'] = subject or None
        try:
            expected = int(data.get('expected_revision', 0))
        except (TypeError, ValueError):
            raise ValueError('核对版本无效')
        request = {**payload, 'expected_revision': expected, 'review_uid': str(data.get('review_uid') or '')}

        def operation():
            prior = self.c.execute('SELECT * FROM ' + TABLE + ' WHERE application_cycle_id=? AND service_kind=?', (payload['application_cycle_id'], payload['service_kind'])).fetchone()
            if prior and (prior['status'] == 'confirmed' or prior['revision'] != expected or request['review_uid'] != prior['uid']):
                raise ValueError('记录已确认或版本变化，请刷新')
            if not prior and expected != 0:
                raise ValueError('核对版本已变化')
            if prior and dict(prior).get('service_subject'):
                components = _service_components(self.c, prior['uid'])
                if components and payload['agreed_aud_cents'] != sum(components.values()):
                    raise ValueError('更正历史议定金额时须一并核对已登记的服务分项')
            if payload['service_kind'] == 'student_visa' and self.c.execute(
                "SELECT 1 FROM revenue_fee_items f JOIN revenue_commercial_cases cc ON f.commercial_case_id=cc.id "
                "WHERE cc.application_cycle_id=? AND f.milestone_code='approved-student-visa' AND f.status<>'cancelled'",
                (payload['application_cycle_id'],)
            ).fetchone():
                raise ValueError('已有独立学生签证收费，请从该收费项目登记收款')
            if payload['service_kind'] in ('guardian_590','visitor_600'):
                self._no_overlap(payload)
            now = self.repo.now()
            fields = list(payload)
            if prior:
                self.c.execute('UPDATE ' + TABLE + ' SET ' + ','.join((f + '=?' for f in fields)) + ",status='draft',revision=revision+1,updated_by=?,updated_at=? WHERE id=?", [*payload.values(), self.actor, now, prior['id']])
                uid = prior['uid']
            else:
                uid = new_uid('historical')
                self.c.execute('INSERT INTO ' + TABLE + '(uid,' + ','.join(fields) + ',status,revision,created_by,created_at,updated_by,updated_at) VALUES(' + ','.join(('?' for _ in range(len(fields) + 7))) + ')', [uid, *payload.values(), 'draft', 1, self.actor, now, self.actor, now])
            return self._row(uid)
        with self._transaction():
            return self.repo.command(idempotency_key=key, command_type='historical_collection_review_saved', aggregate_type='historical_collection', payload=request, actor_user_id=self.actor, operation=operation)

    def correct_draft(self, uid, *, expected_revision, service_kind, service_subject,
                      actual_cents, agreed_aud_cents, reason, key, service_components=None):
        """Correct the identified draft in place so its original proof stays attached."""
        self._authorize(cancel=True)
        subject, reason = service_subject.strip(), reason.strip()
        if not subject or len(subject) > 160 or not 10 <= len(reason) <= 600:
            raise ValueError('请填写更正后的服务名称及依据')
        request = dict(uid=uid, expected_revision=expected_revision, service_kind=service_kind,
                       service_subject=subject, actual_cents=actual_cents,
                       agreed_aud_cents=agreed_aud_cents, reason=reason)
        if service_components is not None:
            if not isinstance(service_components, dict):
                raise ValueError('服务分项须按类别记录澳元议定金额')
            request['service_components'] = dict(service_components)

        def operation():
            before = self._row(uid)
            if before['status'] != 'draft' or before['revision'] != expected_revision or before['payment_id']:
                raise ValueError('历史收款已入账或版本变化')
            if service_kind != before['service_kind'] and self.c.execute(
                'SELECT 1 FROM revenue_historical_receipts WHERE application_cycle_id=? AND service_kind=?',
                (before['application_cycle_id'], service_kind),
            ).fetchone():
                raise ValueError('所选类别已有历史记录，请先核对归属')
            corrected = dict(before, service_kind=service_kind, service_subject=subject,
                             actual_cents=actual_cents, agreed_aud_cents=agreed_aud_cents)
            self._validate(corrected)
            components = request.get('service_components')
            if components is None:
                components = _service_components(self.c, uid)
            if components:
                if (len(components) < 2 or service_kind not in components or 'student_visa' in components
                        or not components.keys() <= supported_kinds(self.c).keys()
                        or any(self._integer(amount, '历史分项') is None for amount in components.values())
                        or sum(components.values()) != agreed_aud_cents):
                    raise ValueError('历史服务分项须包含原类别，且分项金额合计须等于历史议定金额')
                if not actual_cents or not corrected['currency_code'] or not self.c.execute(
                    'SELECT 1 FROM revenue_historical_receipt_evidence WHERE historical_receipt_id=?',
                    (before['id'],),
                ).fetchone():
                    raise ValueError('登记合并收款分项须先核对原币金额与付款凭证')
                for other in reviews(self.c, before['application_cycle_id']):
                    if other['uid'] != uid and other['status'] != 'cancelled' and (
                        other['service_kind'] in components
                        or (other.get('service_subject') and components.keys() & _service_components(self.c, other['uid']).keys())
                    ):
                        raise ValueError('服务分项已有其他历史收款记录，请先核对归属')
            self._no_overlap(corrected, additional_kinds=components)
            if corrected['settled_aud_cents'] is not None and actual_cents != before['actual_cents']:
                raise ValueError('已有澳元结算，请先核对结算依据')
            self.c.execute("""UPDATE revenue_historical_receipts SET service_kind=?,service_subject=?,
                actual_cents=?,agreed_aud_cents=?,revision=revision+1,updated_by=?,updated_at=? WHERE uid=?""",
                (service_kind, subject, actual_cents, agreed_aud_cents, self.actor, self.repo.now(), uid))
            return {**request, 'service_components': components, 'before': before, 'after': self._row(uid)}

        with self._transaction():
            return self.repo.command(idempotency_key=key, command_type='historical_collection_draft_corrected',
                                     aggregate_type='historical_collection', payload=request,
                                     actor_user_id=self.actor, operation=operation)

    def correct_confirmed_amount(self, uid, *, expected_actual_cents, actual_cents, reason, key):
        self._authorize(cancel=True)
        self._integer(expected_actual_cents, '原到账')
        self._integer(actual_cents, '更正后到账')
        reason = reason.strip()
        if actual_cents is None or expected_actual_cents is None or not 10 <= len(reason) <= 600:
            raise ValueError('请填写更正前后金额及核对依据')
        payload = dict(uid=uid, expected_actual_cents=expected_actual_cents,
                       actual_cents=actual_cents, reason=reason)

        def operation():
            receipt = self._row(uid)
            payment = self.c.execute(
                """SELECT p.id,p.uid
                     FROM revenue_payments p
                     JOIN revenue_historical_receipts h ON h.payment_id=p.id
                     JOIN revenue_commercial_cases c ON c.id=h.commercial_case_id
                    WHERE h.uid=? AND h.status='confirmed' AND p.status='confirmed'
                      AND c.student_id=h.student_id AND c.application_cycle_id=h.application_cycle_id
                      AND p.payment_direction='received' AND p.counterparty_kind='client'
                      AND p.external_reference=h.uid AND p.currency_code=h.currency_code
                      AND p.amount_cents=h.actual_cents AND p.received_date=h.received_date
                      AND p.allocated_cents=0
                      AND NOT EXISTS (SELECT 1 FROM revenue_client_payment_allocations a WHERE a.payment_id=p.id)
                      AND NOT EXISTS (SELECT 1 FROM revenue_payment_allocations a WHERE a.payment_id=p.id)
                      AND NOT EXISTS (SELECT 1 FROM revenue_refunds r WHERE r.payment_uid=p.uid)
                      AND EXISTS (SELECT 1 FROM revenue_historical_receipt_evidence e
                                   WHERE e.historical_receipt_id=h.id AND e.evidence_kind='payment_evidence')""",
                (uid,),
            ).fetchone()
            before = self.c.execute(
                f"SELECT {effective_actual_cents_sql('h')} FROM {TABLE} h WHERE h.uid=?", (uid,),
            ).fetchone()[0]
            if not payment or receipt['settled_aud_cents'] is not None or before != expected_actual_cents:
                raise ValueError('历史收款已变更、缺少凭证或存在分配、结算或退款，请重新核对')
            delta = actual_cents - before
            if not delta:
                raise ValueError('更正金额与当前金额相同')
            correction_uid = new_uid('historical-amount')
            amount = abs(delta)
            debit, credit = ('Bank', 'HistoricalClientFunds') if delta > 0 else ('HistoricalClientFunds', 'Bank')
            now = self.repo.now()
            self.c.executemany(
                """INSERT INTO revenue_ledger_entries(
                       uid,account_code,event_type,source_kind,source_uid,commercial_case_id,
                       debit_cents,credit_cents,currency_code,occurred_at,created_by
                   ) VALUES(?,?,'adjustment','historical_client_payment_amount',?,?,?,?,?,?,?)""",
                [(new_uid('ledger'), account, correction_uid, receipt['commercial_case_id'],
                  dr, cr, receipt['currency_code'], now, self.actor)
                 for account, dr, cr in ((debit, amount, 0), (credit, 0, amount))],
            )
            return {**payload, 'correction_uid': correction_uid, 'payment_uid': payment['uid'],
                    'currency_code': receipt['currency_code'], 'delta_cents': delta}

        with self._transaction():
            return self.repo.command(idempotency_key=key, command_type=AMOUNT_CORRECTION,
                                     aggregate_type='historical_collection', payload=payload,
                                     actor_user_id=self.actor, operation=operation)

    def _no_overlap(self, row, *, additional_kinds=()):
        from revenue.visa_fee_policy import signed_student_visa_package, fully_executed_contracts
        historical_kinds = {row['service_kind'], *additional_kinds}
        case = self.c.execute('SELECT * FROM revenue_commercial_cases WHERE application_cycle_id=?', (row['application_cycle_id'],)).fetchone()
        if case and case['student_id'] != row['student_id']:
            raise ValueError('财务档案的学生归属不一致')
        if case:
            fees = self.c.execute("SELECT f.milestone_code,s.canonical_json FROM revenue_fee_items f JOIN revenue_rule_snapshots s ON s.id=f.rule_snapshot_id WHERE f.commercial_case_id=? AND f.status<>'cancelled'", (case['id'],))
            for fee in fees:
                if fee_kind(fee[0]) not in historical_kinds:
                    continue
                if row['service_kind'] == 'student_visa':
                    try:
                        items = [item for item in json.loads(fee[1])['items'] if item.get('milestone_code') == fee[0]]
                        identities = {item.get('visa_case_id') for item in items}
                    except (TypeError, ValueError, KeyError):
                        raise ValueError('已有签证收费归属待核实')
                    if identities and None not in identities and row['visa_case_id'] not in identities:
                        continue
                raise ValueError('已有同项正式收费或套餐记录，请先对账，不能重复登记历史收款')
        if row['service_kind'] == 'student_visa':
            contracts = self.c.execute('SELECT * FROM contracts WHERE student_id=? AND application_cycle_id=?', (row['student_id'], row['application_cycle_id'])).fetchall()
            if len(fully_executed_contracts(contracts)) > 1:
                raise ValueError('多份有效已签合同的签证覆盖尚待核实')
            if signed_student_visa_package(contracts, row['student_id']):
                raise ValueError('已有签证套餐覆盖，请先核对，不能重复登记900')

    def confirm(self, uid, revision, key, *, acknowledged=False):
        self._authorize()
        if acknowledged is not True:
            raise ValueError('请明确确认历史金额、币种、日期及核对来源')

        def operation():
            row = self._row(uid)
            if row['status'] != 'draft' or row['revision'] != int(revision):
                raise ValueError('核对版本已变化或已确认')
            cy = self._cycle(row['student_id'], row['application_cycle_id'])
            self._validate(row)
            if not row['claimed_received'] or not row['actual_cents'] or (not row['currency_code']) or (not row['received_date']):
                raise ValueError('金额、币种、日期或收款确认尚不完整，不能正式登记')
            method = CLIENT_PAYMENT_METHODS.get(row['method_code'])
            if not method or method[0] != row['currency_code']:
                raise ValueError('付款方式与原币不一致')
            if row['service_kind'] == 'student_visa':
                from revenue.visa_fee_policy import visa_subclass
                visa = self.c.execute('SELECT * FROM visa_cases WHERE id=?', (row['visa_case_id'],)).fetchone() if row['visa_case_id'] is not None else None
                if not visa or visa_subclass(dict(visa)) != '500':
                    raise ValueError('请核实独立500学生签证案件，不能关联陪读或未知签证类别')
                if row['contract_state'] == 'not_required' and cy['education_stream'] != 'higher_education':
                    raise ValueError('大学免申请服务费的教育类别尚待核实')
            self._no_overlap(row, additional_kinds=_service_components(self.c, uid) if row.get('service_subject') else ())
            if row['settled_aud_cents'] is not None and row['agreed_aud_cents'] is None:
                raise ValueError('AUD分配缺少原议定金额依据')
            if row['agreed_aud_cents'] is not None and row['settled_aud_cents'] is not None and (row['settled_aud_cents'] > row['agreed_aud_cents']):
                raise ValueError('AUD结算超过历史议定金额')
            if row['currency_code'] == 'AUD' and row['settled_aud_cents'] is not None and (row['settled_aud_cents'] > row['actual_cents']):
                raise ValueError('AUD结算超过实际到账')
            if row['currency_code'] == 'CNY' and row['settled_aud_cents'] is not None:
                raise ValueError('人民币历史到账本轮不做AUD分配，请单独核实换算依据')
            now = self.repo.now()
            service = RevenueService(self.repo)
            existing = self.c.execute('SELECT * FROM revenue_commercial_cases WHERE application_cycle_id=?', (row['application_cycle_id'],)).fetchone()
            case = dict(existing) if existing else service.open_case(row['application_cycle_id'], self.actor, 'historical-case:' + str(row['application_cycle_id']))
            if not existing and cy['status'] != 'active':
                self.c.execute("UPDATE revenue_commercial_cases SET status='closed',closed_at=? WHERE id=?", (now, case['id']))
            method_row = self.c.execute('SELECT id FROM revenue_payment_methods WHERE method_code=?', (row['method_code'],)).fetchone()
            payment_uid = new_uid('historical-payment')
            self.c.execute("INSERT INTO revenue_payments(uid,payment_direction,counterparty_kind,payment_method_id,external_reference,received_date,amount_cents,allocated_cents,currency_code,status,confirmed_by,confirmed_at) VALUES(?,'received','client',?,?,?,?,0,?,'confirmed',?,?)", (payment_uid, method_row[0] if method_row else None, row['uid'], row['received_date'], row['actual_cents'], row['currency_code'], self.actor, now))
            payment = self.c.execute('SELECT id FROM revenue_payments WHERE uid=?', (payment_uid,)).fetchone()[0]
            for account, debit, credit in [('Bank', row['actual_cents'], 0), ('HistoricalClientFunds', 0, row['actual_cents'])]:
                self.c.execute("INSERT INTO revenue_ledger_entries(uid,account_code,event_type,source_kind,source_uid,commercial_case_id,debit_cents,credit_cents,currency_code,occurred_at,created_by) VALUES(?,?,'received','historical_client_payment',?,?,?,?,?,?,?)", (new_uid('ledger'), account, payment_uid, case['id'], debit, credit, row['currency_code'], row['received_date'], self.actor))
            self.c.execute('UPDATE ' + TABLE + " SET status='confirmed',revision=revision+1,payment_id=?,commercial_case_id=?,updated_by=?,updated_at=? WHERE id=?", (payment, case['id'], self.actor, now, row['id']))
            return self._row(uid)
        with self._transaction():
            return self.repo.command(idempotency_key=key, command_type='historical_collection_confirmed', aggregate_type='historical_collection', payload={'uid': uid, 'revision': int(revision), 'acknowledged': True}, actor_user_id=self.actor, operation=operation)

    def cancel(self, uid, revision, key):
        self._authorize(cancel=True)

        def operation():
            row = self._row(uid)
            if row['status'] != 'draft' or row['revision'] != int(revision):
                raise ValueError('只能取消当前待核实记录')
            self.c.execute('UPDATE ' + TABLE + " SET status='cancelled',revision=revision+1,updated_by=?,updated_at=? WHERE id=?", (self.actor, self.repo.now(), row['id']))
            return self._row(uid)
        with self._transaction():
            return self.repo.command(idempotency_key=key, command_type='historical_collection_cancelled', aggregate_type='historical_collection', payload={'uid': uid, 'revision': int(revision)}, actor_user_id=self.actor, operation=operation)

    def attach(self, uid, document_uid, kind, key):
        self._authorize()
        if kind not in {'payment_evidence', 'external_receipt'}:
            raise ValueError('凭证类型无效')

        def operation():
            row = self._row(uid)
            if row['status'] == 'cancelled':
                raise ValueError('已取消核对不能补传凭证，请先重新核对')
            doc = self.repo.require_by_uid('revenue_documents', document_uid)
            if doc['document_kind'] != 'historical_' + kind or doc['mime_type'] not in {'application/pdf', 'image/png', 'image/jpeg'}:
                raise ValueError('只能关联本入口登记的历史凭证')
            prior = self.c.execute('SELECT h.student_id FROM revenue_historical_receipt_evidence e JOIN ' + TABLE + ' h ON h.id=e.historical_receipt_id WHERE e.document_id=?', (doc['id'],)).fetchall()
            if any((p[0] != row['student_id'] for p in prior)):
                raise ValueError('凭证属于其他学生')
            self.c.execute('INSERT INTO revenue_historical_receipt_evidence(uid,historical_receipt_id,document_id,evidence_kind,created_by,created_at) VALUES(?,?,?,?,?,?)', (new_uid('historical-evidence'), row['id'], doc['id'], kind, self.actor, self.repo.now()))
            return {'uid': uid, 'document_uid': document_uid, 'kind': kind}
        with self._transaction():
            return self.repo.command(idempotency_key=key, command_type='historical_collection_evidence_added', aggregate_type='historical_collection', payload={'uid': uid, 'document_uid': document_uid, 'kind': kind}, actor_user_id=self.actor, operation=operation)
