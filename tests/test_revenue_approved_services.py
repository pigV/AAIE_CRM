"""Service-only correction, independent parent fees and original-currency list."""
from pathlib import Path
import sqlite3
import unittest

from revenue.approved_visa_fees import approve_parent_fee, correct_university_visa_fee
from revenue.client_payments import ClientPaymentService
from revenue.historical_receipt_views import page_data
from revenue.historical_receipts import HistoricalReceiptService, blocks_repricing, service_label
from revenue.read_models import RevenueReadModels
from revenue.repository import RevenueRepository
from revenue.services import RevenueService
from revenue.views import render_revenue_workspace_page
from tests import test_revenue_client_payment_v1 as fixtures
from tests.revenue_test_support import RevenueDatabaseFixture

MIGRATIONS = Path(__file__).resolve().parents[1] / 'migrations'


class ApprovedServiceTests(RevenueDatabaseFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.connection = self.connect()
        db = self.connection
        fixtures.RevenueClientPaymentV1Tests._seed_fee(self)
        fixtures.RevenueClientPaymentV1Tests._seed_payment_methods(self)
        db.executescript("""
            ALTER TABLE users ADD COLUMN role_id INTEGER DEFAULT 1;
            ALTER TABLE users ADD COLUMN is_active INTEGER DEFAULT 1;
            ALTER TABLE users ADD COLUMN deleted_at TEXT;
            CREATE TABLE roles(id INTEGER PRIMARY KEY,name TEXT);
            INSERT INTO roles VALUES(1,'Admin');
            ALTER TABLE students ADD COLUMN passport_first_name TEXT DEFAULT 'Test';
            ALTER TABLE students ADD COLUMN passport_last_name TEXT DEFAULT 'Student';
            ALTER TABLE students ADD COLUMN application_stream TEXT DEFAULT 'higher_education';
            ALTER TABLE visa_cases ADD COLUMN student_id TEXT;
            ALTER TABLE visa_cases ADD COLUMN visa_subclass TEXT;
            ALTER TABLE visa_cases ADD COLUMN visa_type TEXT;
            ALTER TABLE visa_cases ADD COLUMN visa_case_name TEXT;
            ALTER TABLE visa_cases ADD COLUMN applicant_name TEXT;
            ALTER TABLE visa_cases ADD COLUMN case_type TEXT;
            ALTER TABLE visa_cases ADD COLUMN archived_at TEXT;
            CREATE TABLE parents(id INTEGER PRIMARY KEY, student_id TEXT, passport_first_name TEXT, passport_last_name TEXT);
            INSERT INTO parents VALUES (5,'S-REVENUE','Test','Parent');
        """)
        for number in ('053','056','057','058','064','067','070','071'):
            path, = MIGRATIONS.glob(f'*_{number}_*.sql')
            db.executescript(path.read_text())
        self.repo = RevenueRepository(db)
        self.history = HistoricalReceiptService(self.repo, 1, 'Admin')
        self.student = dict(student_id='S-REVENUE', cycle_id=100, actor=1, reason='Approved test service')

    def pay(self, uid, key):
        return ClientPaymentService(self.repo).record_client_payment(
            fee_item_uid=uid, payment_method_code='au_personal_account', actual_currency_code='AUD',
            actual_amount_cents=90000, allocated_base_cents=90000, received_date='2026-09-01',
            external_reference=None, evidence_document_uid=None, actor_user_id=1, actor_role='Admin',
            actor_has_revenue_access=False, idempotency_key=key)

    def draft(self, kind):
        return self.history.save(dict(student_id='S-REVENUE', application_cycle_id=100, service_kind=kind,
            claimed_received=True, actual_cents=1191888, currency_code='CNY', method_code='alipay',
            received_date='2026-09-01', contract_state='historical_missing',
            source_note='Synthetic evidence from a prior transaction'), 'draft:' + kind)

    def test_guardian_backfill_creates_only_one_fee_without_visa_or_payment(self):
        from revenue.approved_visa_fees import guardian_fee_backfill

        self.connection.executescript("""
            ALTER TABLE students ADD COLUMN form_data_json TEXT;
            ALTER TABLE students ADD COLUMN deleted_at TEXT;
            ALTER TABLE parents ADD COLUMN parent_type TEXT DEFAULT 'father';
        """)
        self.connection.execute("UPDATE students SET form_data_json=? WHERE student_id='S-REVENUE'",
                                ('{"requires_parent_accompaniment":"是","accompanying_person_relationship":"父亲"}',))
        self.connection.commit()
        args = dict(actor=1, reason="Synthetic approval", apply=True)
        created, = guardian_fee_backfill(self.repo, **args)
        self.assertEqual((created["status"], created["parent_id"], created["net_cents"]), ("created", 5, 90000))
        replay, = guardian_fee_backfill(self.repo, **args)
        self.assertEqual(replay["status"], "existing_charge_or_history")
        self.assertEqual(1, self.connection.execute("SELECT count(*) FROM revenue_fee_items WHERE milestone_code='guardian-590'").fetchone()[0])
        for table in ("visa_cases", "revenue_payments"):
            self.assertEqual(0, self.connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0])

    def test_approved_window_has_one_payment_and_no_fake_visa(self):
        for code in ('guardian-590', 'visitor-600'):
            args = dict(self.student, parent_id=5, milestone=code)
            fee = approve_parent_fee(self.repo, **args)
            self.assertEqual(fee, approve_parent_fee(self.repo, **args))
            self.assertEqual(self.pay(fee['uid'],code), self.pay(fee['uid'],code))
            with self.assertRaises(ValueError):
                self.pay(fee['uid'],code+'-over')
            kind = 'guardian_590' if code=='guardian-590' else 'visitor_600'
            self.assertTrue(blocks_repricing(self.connection,100,kind))
            with self.assertRaises(ValueError):
                self.draft(kind)
        self.assertEqual(0, self.connection.execute('SELECT count(*) FROM visa_cases').fetchone()[0])
        self.assertEqual(2, self.connection.execute('SELECT count(*) FROM revenue_payments').fetchone()[0])

    def test_missing_parent_revoked_authority_and_changed_owner(self):
        args = dict(self.student, milestone='guardian-590')
        with self.assertRaises(ValueError):
            approve_parent_fee(self.repo, parent_id=88, **args)
        with self.assertRaises(PermissionError):
            approve_parent_fee(self.repo, parent_id=5, **dict(args,actor=9999))
        fee = approve_parent_fee(self.repo, parent_id=5, **args)
        self.connection.execute("UPDATE parents SET student_id='OTHER'")
        with self.assertRaisesRegex(ValueError, '归属'):
            self.pay(fee['uid'],'invalid')
        self.assertFalse(self.connection.execute('SELECT 1 FROM revenue_payments').fetchone())

    def test_correct_draft_keeps_the_original_transaction_and_proof(self):
        db = self.connection
        draft = self.draft('other_application')
        proof = RevenueService(self.repo).register_document(
            'historical_payment_evidence', 'example.jpg', 'a' * 64, 'image/jpeg',
            100, 'upload', 1, 'historical-proof',
        )
        self.history.attach(draft['uid'], proof['uid'], 'payment_evidence', 'link-historical-proof')
        revision = self.history._row(draft['uid'])['revision']
        details = dict(expected_revision=revision, service_kind='other_application',
                       service_subject='学生 A$2,200＋妈妈陪读 A$900', actual_cents=1437857,
                       agreed_aud_cents=310000, reason='Original receipt and service scope verified',
                       key='correct-draft')
        result = self.history.correct_draft(draft['uid'], **details)
        self.assertEqual(result, self.history.correct_draft(draft['uid'], **details))
        row = page_data(db, 'S-REVENUE')['rows'][0]
        self.assertEqual('学生 A$2,200＋妈妈陪读 A$900', service_label(row))
        self.assertEqual((1437857, 'CNY', 310000, None, 'draft'),
                         (row['actual_cents'], row['currency_code'], row['agreed_aud_cents'],
                          row['settled_aud_cents'], row['status']))
        self.assertEqual(draft['uid'], row['uid'])
        self.assertEqual(proof['uid'], row['evidence'][0]['document_uid'])
        self.assertEqual(1, db.execute('SELECT count(*) FROM revenue_historical_receipts').fetchone()[0])
        self.assertEqual(0, db.execute('SELECT count(*) FROM revenue_payments').fetchone()[0])
        with self.assertRaisesRegex(ValueError, '版本'):
            self.history.correct_draft(draft['uid'], **dict(details, key='stale-correction'))

    def test_visitor_collection_label_uses_application_service_wording(self):
        self.assertEqual('爸爸旅游签证申请服务费',
                         service_label({'service_kind': 'visitor_600', 'service_subject': '爸爸'}))

    def test_visa_only_correction_leaves_contract_and_snapshot_unchanged(self):
        db = self.connection
        db.execute("UPDATE application_cycles SET education_stream='higher_education'")
        db.execute("UPDATE revenue_fee_items SET milestone_code='k12-new'")
        def sources():
            return [db.execute('SELECT * FROM '+table).fetchall() for table in ('contracts','revenue_rule_snapshots')]
        before = sources()
        fee = correct_university_visa_fee(self.repo,fee_uid='fee-1',**self.student)
        self.assertEqual(fee, correct_university_visa_fee(self.repo,fee_uid='fee-1',**self.student))
        self.assertEqual(before, sources())
        self.assertEqual(90000,fee['after']['net_cents'])
        self.assertTrue(blocks_repricing(db,100,'client_service'))
        self.assertTrue(blocks_repricing(db,100,'student_visa'))
        self.assertFalse(blocks_repricing(db,100,'guardian_590'))
        self.assertEqual(0,self.pay('fee-1','pay')['fee_summary']['outstanding_base_cents'])

    def test_list_shows_draft_amount_without_confirming_or_counting_cancelled_rows(self):
        self.draft('guardian_590')
        other = self.draft('other_application')
        self.history.cancel(other['uid'], other['revision'], 'cancel-other')
        page = RevenueReadModels(self.connection).workspace('cases', {})
        self.assertEqual([('2026-09-01','CNY','alipay',1191888)], page['rows'][0]['collection_lines'])
        for mobile in (False, True):
            html = render_revenue_workspace_page(page, 'csrf', mobile=mobile)
            self.assertIn('支付宝 CNY 11,918.88', html)
            self.assertNotIn('收款待核实', html)
            self.assertNotIn('历史收款资料', html)
        self.assertEqual(0, self.connection.execute('SELECT COUNT(*) FROM revenue_payments').fetchone()[0])

    def test_history_is_one_line_per_payment_with_separate_currencies(self):
        self.pay('fee-1','aud')
        for kind in ('guardian_590','visitor_600','other_application'):
            r = self.draft(kind)
            self.assertEqual(r, self.draft(kind))
            self.assertEqual(kind, page_data(self.connection,'S-REVENUE')['rows'][0]['service_kind'])
            self.history.confirm(r['uid'],1,'post:'+kind,acknowledged=True)
        model = RevenueReadModels(self.connection)
        page = model.workspace('cases',{'student':'S-REVENUE'})
        self.assertEqual(4,len(page['rows'][0]['collection_lines']))
        for mobile in (False, True):
            html = render_revenue_workspace_page(page,'csrf',mobile=mobile)
            self.assertIn('支付宝 CNY 11,918.88',html)
            self.assertIn('澳洲私人账号 AUD 900.00',html)
            self.assertIn('href="/students/S-REVENUE"',html)
            self.assertIn('大学',html)
            self.assertIn('收费金额',html)
            self.assertNotIn('收费状态</',html)
        with self.assertRaises(sqlite3.IntegrityError):
            self.connection.execute('UPDATE revenue_historical_receipts SET actual_cents=1')
