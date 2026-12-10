"""The intake receivable and the staff's decision to open a 590 case are separate."""
import json
from pathlib import Path
import sqlite3
import unittest
from tests import test_parent_guardian_intake_fee as support
from tests.test_transfer_intake_handoff import NOW


class GuardianCaseConfirmationTests(unittest.TestCase):
    def setUp(self):
        self.f = support.ParentGuardianIntakeFeeTests(); self.f.setUp(); self.addCleanup(self.f.doCleanups)
        self.c = self.f.c

    def insert_case(self, name='Parent Father', cycle=991, student='S2'):
        return self.c.execute("""INSERT INTO visa_cases(student_id,application_cycle_id,visa_type,
            visa_subclass,case_type,application_type,applicant_name,main_applicant,status,result_status,
            created_by,created_at,updated_at) VALUES(?,?,'590 Guardian Visa','590','590 Guardian Visa',
            'New Application',?,?,'Draft','Pending',1,?,?)""",(student,cycle,name,name,NOW,NOW)).lastrowid

    def bind(self, cid, name='Parent Father', cycle=991, student='S2'):
        from revenue.parent_guardian_intake import bind_guardian_intake_fee
        return bind_guardian_intake_fee(self.c, student, cycle, cid, name,
            actor_user_id=1, occurred_at=NOW)

    def test_intake_replay_creates_one_receivable_without_case_or_payment(self):
        result=self.f.submit(); self.f.submit()
        self.assertEqual([('guardian-590',90000)], self.f.fee_rows())
        self.assertEqual(0,self.c.execute('SELECT count(*) FROM visa_cases').fetchone()[0])
        self.assertIsNone(result['visa_case_id'])
        self.assertEqual(0,self.c.execute('SELECT count(*) FROM revenue_payments').fetchone()[0])

    def _record_guardian_payment(self, fee_uid):
        from revenue.client_payments import ClientPaymentService
        from revenue.repository import RevenueRepository

        return ClientPaymentService(RevenueRepository(self.c)).record_client_payment(
            fee_item_uid=fee_uid, payment_method_code='alipay',
            actual_currency_code='CNY', actual_amount_cents=402900,
            allocated_base_cents=90000, received_date=NOW[:10],
            external_reference=None, evidence_document_uid=None,
            actor_user_id=1, actor_role='Admin', actor_has_revenue_access=True,
            idempotency_key='record-parent-payment',
        )

    def test_unbound_intake_fee_explains_staff_confirmation_without_mutating_records(self):
        fee_uid = self.f.submit()['aggregate_uid']
        with self.assertRaisesRegex(ValueError, '工作人员.*确认建案.*请勿重复登记'):
            self._record_guardian_payment(fee_uid)

        self.assertEqual(0, self.c.execute('SELECT count(*) FROM visa_cases').fetchone()[0])
        self.assertEqual(0, self.c.execute('SELECT count(*) FROM revenue_payments').fetchone()[0])
        self.assertEqual([('guardian-590', 90000)], self.f.fee_rows())

    def test_bound_intake_fee_explains_finance_review_without_duplicate_payment(self):
        fee_uid = self.f.submit()['aggregate_uid']
        self.bind(self.insert_case())
        self.c.commit()
        with self.assertRaisesRegex(ValueError, '已关联.*请交财务核对.*请勿重复登记'):
            self._record_guardian_payment(fee_uid)

        self.assertEqual(1, self.c.execute('SELECT count(*) FROM visa_cases').fetchone()[0])
        self.assertEqual(0, self.c.execute('SELECT count(*) FROM revenue_payments').fetchone()[0])
        self.assertEqual([('guardian-590', 90000)], self.f.fee_rows())

    def _apply_guardian_payment_migrations(self):
        migrations = Path(__file__).resolve().parents[1] / 'migrations'
        authority = '20261210_064_confirmed_guardian_fee_authority'
        for name in ('20261125_056_visa_payment_authority',
                     '20261125_057_visa_allocation_recheck',
                     '20261125_058_visa_receipt_snapshots',
                     '20261210_062_cn_personal_payment_method', authority):
            self.c.executescript((migrations / f'{name}.sql').read_text())
        check = (migrations / 'checks' / f'{authority}_forward_check.sql').read_text()
        self.assertEqual(1, self.c.execute(check).fetchone()[0])

    def test_staff_bound_intake_fee_can_be_collected_and_receipted_without_snapshot_edit(self):
        from revenue.client_payments import ClientPaymentService
        from revenue.repository import RevenueRepository
        from tests.revenue_secure_test_support import managed_secure_directory

        fee_uid = self.f.submit()['aggregate_uid']
        case_id = self.insert_case()
        self.c.execute('UPDATE visa_cases SET visa_subclass=NULL WHERE id=?', (case_id,))
        self.bind(case_id)
        original = tuple(self.c.execute('SELECT * FROM revenue_rule_snapshots').fetchone())
        self.c.commit()
        self._apply_guardian_payment_migrations()

        payment = self._record_guardian_payment(fee_uid)
        self.assertEqual(payment, self._record_guardian_payment(fee_uid))
        receipt = ClientPaymentService(RevenueRepository(self.c)).issue_client_receipt(
            payment_uid=payment['uid'], document_root=managed_secure_directory(self) / 'pdf',
            actor_user_id=1, actor_role='Admin', actor_has_revenue_access=True,
            idempotency_key='issue-parent-receipt', issuer_name='AAIE TEST',
            issuer_abn='12345678901',
        )['snapshot']
        self.assertEqual((case_id, 'Parent Father', 991, 'CNY', 402900, 90000), (
            receipt['visa_case_id'], receipt['applicant_name'], receipt['application_cycle_id'],
            receipt['actual_currency_code'], receipt['actual_amount_cents'], receipt['allocated_base_cents'],
        ))
        self.assertEqual(original, tuple(self.c.execute('SELECT * FROM revenue_rule_snapshots').fetchone()))
        self.assertEqual(1, self.c.execute('SELECT count(*) FROM revenue_payments').fetchone()[0])
        self.assertEqual(0, self.c.execute('SELECT count(*) FROM revenue_fee_item_contract_links').fetchone()[0])

    def test_guardian_payment_guards_require_the_exact_active_staff_bound_case(self):
        fee_uid = self.f.submit()['aggregate_uid']
        case_id = self.insert_case()
        wrong_case_id = self.insert_case('Other Parent')
        self.bind(case_id)
        self.c.commit()
        self._apply_guardian_payment_migrations()
        fee_id, commercial_case_id = self.c.execute(
            'SELECT id, commercial_case_id FROM revenue_fee_items WHERE uid=?', (fee_uid,)
        ).fetchone()
        for scenario, rejected_id in (('other parent', wrong_case_id),
                                      ('changed confirmation', wrong_case_id),
                                      ('archived case', case_id)):
            with self.subTest(scenario=scenario):
                self.c.execute('SAVEPOINT invalid_binding')
                if scenario == 'changed confirmation':
                    self.c.execute('''UPDATE revenue_idempotency_receipts
                        SET result_json=json_set(result_json,'$.visa_case_id',?)
                        WHERE idempotency_key='parent-guardian-fee-binding:991' ''', (wrong_case_id,))
                if scenario == 'archived case':
                    self.c.execute('UPDATE visa_cases SET archived_at=? WHERE id=?', (NOW, case_id))
                with self.assertRaisesRegex(sqlite3.IntegrityError, 'student/cycle/snapshot mismatch'):
                    self.c.execute('''INSERT INTO revenue_fee_item_visa_links
                        (uid, fee_item_id, visa_case_id, commercial_case_id, created_by, created_at)
                        VALUES('invalid-guardian-link', ?, ?, ?, 1, ?)''',
                        (fee_id, rejected_id, commercial_case_id, NOW))
                self.c.execute('ROLLBACK TO invalid_binding')
                self.c.execute('RELEASE invalid_binding')
        self.c.execute('UPDATE visa_cases SET archived_at=? WHERE id=?', (NOW, case_id))
        with self.assertRaises(ValueError):
            self._record_guardian_payment(fee_uid)
        self.assertEqual(0, self.c.execute('SELECT count(*) FROM revenue_payments').fetchone()[0])

    def test_explicit_case_binding_reuses_exact_fee_and_immutable_snapshot(self):
        result=self.f.submit(); before=[tuple(r) for r in self.c.execute('SELECT * FROM revenue_rule_snapshots')]
        cid=self.insert_case(); bound=self.bind(cid)
        self.assertEqual(result['aggregate_uid'],bound['aggregate_uid'])
        self.assertEqual(bound,self.bind(cid))
        from revenue.operational_integration import process_revenue_visa_change
        for _ in range(2):
            daily=process_revenue_visa_change(self.c,cid,1,NOW)
            self.assertEqual(result['aggregate_uid'],daily['fee_items'][0]['uid'])
        self.assertEqual([('guardian-590',90000)],self.f.fee_rows())
        self.assertEqual(before,[tuple(r) for r in self.c.execute('SELECT * FROM revenue_rule_snapshots')])
        from revenue.visa_fee_policy import fee_visa_case
        self.assertEqual(cid,fee_visa_case(self.c,result['aggregate_uid'])['id'])
        self.assertEqual(1,self.c.execute("SELECT count(*) FROM revenue_audit_events WHERE action='parent_guardian_fee_bound'").fetchone()[0])

    def test_name_scope_and_second_case_cannot_steal_fee(self):
        self.f.submit(); wrong=self.insert_case('Other Parent')
        self.assertIsNone(self.bind(wrong,'Other Parent'))
        cid=self.insert_case();self.bind(cid)
        other=self.insert_case()
        with self.assertRaises(ValueError): self.bind(other)
        self.assertEqual([('guardian-590',90000)],self.f.fee_rows())

    def test_transfer_fee_still_created_once_without_590_case(self):
        self.f.submit(transfer=True)
        result=self.f.fixture.attempt();self.assertEqual('completed',result['status'])
        self.f.fixture.attempt()
        self.assertEqual([90000,240000],[v for _,v in self.f.fee_rows()])
        self.assertEqual(0,self.c.execute('SELECT count(*) FROM visa_cases').fetchone()[0])

    def test_direct_daily_event_binds_pending_fee_without_duplicate(self):
        result=self.f.submit();cid=self.insert_case()
        from revenue.operational_integration import process_revenue_visa_change
        daily=process_revenue_visa_change(self.c,cid,1,NOW)
        self.assertEqual([result['aggregate_uid']],[r['uid'] for r in daily['fee_items']])
        self.assertEqual([('guardian-590',90000)],self.f.fee_rows())

    def test_existing_historical_intake_case_and_fee_are_reused(self):
        from revenue.parent_guardian_intake import automatic_guardian_draft, _fee_key
        from revenue.operational_integration import process_revenue_visa_change
        from revenue.repository import RevenueRepository
        import hashlib
        self.f.submit(confirmed=False)
        cid=self.insert_case()
        daily=process_revenue_visa_change(self.c,cid,1,NOW)
        fee=daily['fee_items'][0]
        legacy={'aggregate_uid':fee['uid'],'student_id':'S2','visa_case_id':cid,'created_draft':True,
            'applicant_digests':[hashlib.sha256(name.encode()).hexdigest() for name in ('parent father','father parent')]}
        RevenueRepository(self.c).command(idempotency_key=_fee_key(991),
            command_type='parent_guardian_fee_created',aggregate_type='fee_item',
            payload={'student_id':'S2','cycle_id':991},actor_user_id=1,operation=lambda:legacy)
        self.assertEqual(cid,automatic_guardian_draft(self.c,'S2',991,'Father Parent'))
        self.assertEqual(legacy,self.f.submit())
        self.assertEqual(fee['uid'],process_revenue_visa_change(self.c,cid,1,NOW)['fee_items'][0]['uid'])
        self.assertEqual([('guardian-590',90000)],self.f.fee_rows())

    def test_bound_case_name_edit_does_not_reprice_or_duplicate_fee(self):
        self.f.submit();cid=self.insert_case();self.bind(cid)
        self.c.execute("UPDATE visa_cases SET applicant_name='Corrected Parent' WHERE id=?",(cid,))
        from revenue.operational_integration import process_revenue_visa_change
        self.assertEqual(1,len(process_revenue_visa_change(self.c,cid,1,NOW)['fee_items']))
        self.assertEqual([('guardian-590',90000)],self.f.fee_rows())

    def test_cancelled_pending_fee_cannot_be_reused_or_recreated(self):
        result=self.f.submit();cid=self.insert_case()
        self.c.execute("UPDATE revenue_fee_items SET status='cancelled' WHERE uid=?",(result['aggregate_uid'],))
        with self.assertRaises(ValueError):self.bind(cid)
        from revenue.operational_integration import process_revenue_visa_change
        with self.assertRaises(ValueError):process_revenue_visa_change(self.c,cid,1,NOW)
        self.assertEqual(1,self.c.execute('SELECT count(*) FROM revenue_fee_items').fetchone()[0])

    def test_second_parent_case_keeps_own_fee_after_father_intake_binding(self):
        from revenue.operational_integration import process_revenue_visa_change
        receipt=self.f.submit();father=self.insert_case();self.bind(father)
        mother=self.insert_case('Parent Mother')
        self.assertIsNone(self.bind(mother,'Parent Mother'))
        first=process_revenue_visa_change(self.c,mother,1,NOW)
        replay=process_revenue_visa_change(self.c,mother,1,NOW)
        self.assertEqual(first['fee_items'][0]['uid'],replay['fee_items'][0]['uid'])
        self.assertNotEqual(receipt['aggregate_uid'],first['fee_items'][0]['uid'])
        self.assertEqual([('guardian-590',90000),('guardian-590',90000)],self.f.fee_rows())

    def test_renewal_case_keeps_own_fee_after_original_intake_binding(self):
        from revenue.operational_integration import process_revenue_visa_change
        receipt=self.f.submit();father=self.insert_case();self.bind(father)
        renewal=self.insert_case()
        self.c.execute("UPDATE visa_cases SET application_type='Renewal' WHERE id=?",(renewal,))
        self.assertIsNone(self.bind(renewal))
        first=process_revenue_visa_change(self.c,renewal,1,NOW)
        replay=process_revenue_visa_change(self.c,renewal,1,NOW)
        self.assertEqual(first['fee_items'][0]['uid'],replay['fee_items'][0]['uid'])
        self.assertNotEqual(receipt['aggregate_uid'],first['fee_items'][0]['uid'])
        self.assertEqual(2,self.c.execute('SELECT count(*) FROM revenue_fee_items').fetchone()[0])
