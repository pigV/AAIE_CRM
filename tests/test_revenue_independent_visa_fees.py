import unittest
from pathlib import Path

from revenue.client_fee_rules import FeeRuleAuthorityService
from revenue.independent_visa_fees import IndependentVisaPayments, backfill_fees, fee_rows
from revenue.repository import RevenueRepository
from revenue.services import RevenueService
from tests.revenue_test_support import RevenueDatabaseFixture
from visa_applicant_candidate import create_applicant, create_case


MIGRATIONS = Path(__file__).resolve().parents[1] / 'migrations'


class IndependentVisaFeesTests(RevenueDatabaseFixture, unittest.TestCase):
    stamp = '2026-12-15T04:00:00+00:00'

    def setUp(self):
        super().setUp()
        self.db = self.connect()
        self.repo = RevenueRepository(self.db, now=lambda: self.stamp)
        self.db.executescript("""
            CREATE TABLE roles(id INTEGER PRIMARY KEY,name TEXT);
            INSERT INTO roles VALUES(1,'Admin');
            ALTER TABLE users ADD COLUMN role_id INTEGER DEFAULT 1;
            ALTER TABLE users ADD COLUMN is_active INTEGER DEFAULT 1;
            ALTER TABLE users ADD COLUMN deleted_at TEXT;
            CREATE TABLE visa_applicants (
                id INTEGER PRIMARY KEY,name TEXT,email TEXT,created_by INTEGER,created_at TEXT
            );
            ALTER TABLE visa_cases ADD COLUMN applicant_id INTEGER REFERENCES visa_applicants(id);
            ALTER TABLE visa_cases ADD COLUMN student_id TEXT REFERENCES students(student_id);
            ALTER TABLE visa_cases ADD COLUMN visa_case_name TEXT;
            ALTER TABLE visa_cases ADD COLUMN visa_type TEXT;
            ALTER TABLE visa_cases ADD COLUMN visa_subclass TEXT;
            ALTER TABLE visa_cases ADD COLUMN case_type TEXT;
            ALTER TABLE visa_cases ADD COLUMN applicant_name TEXT;
            ALTER TABLE visa_cases ADD COLUMN main_applicant TEXT;
            ALTER TABLE visa_cases ADD COLUMN case_owner TEXT;
            ALTER TABLE visa_cases ADD COLUMN created_at TEXT;
            ALTER TABLE visa_cases ADD COLUMN updated_at TEXT;
            ALTER TABLE visa_cases ADD COLUMN archived_at TEXT;
            ALTER TABLE visa_cases ADD COLUMN application_type TEXT;
            ALTER TABLE visa_cases ADD COLUMN status TEXT DEFAULT 'Draft';
            CREATE TABLE revenue_fee_item_visa_links(fee_item_id INTEGER,visa_case_id INTEGER);
        """)
        self.db.executescript((MIGRATIONS / '20261215_072_independent_visa_fees.sql').read_text())
        FeeRuleAuthorityService(self.repo).initialize_2026(
            actor_user_id=1, actor_role='Admin', idempotency_key='initialize-visa-rule-test',
        )

    def activate(self):
        self.db.execute("""INSERT INTO revenue_module_state(id,status,cutover_at,activated_by,updated_at)
            VALUES(1,'active','2026-01-01',1,?) ON CONFLICT(id) DO UPDATE SET
            status='active',cutover_at=excluded.cutover_at""", (self.stamp,))
        self.db.commit()

    def case(self, subclass):
        applicant = create_applicant(self.db, name='Fixture Visa Applicant', email='', actor_id=1, stamp=self.stamp)
        return create_case(self.db, applicant_id=applicant, subclass=subclass, actor_id=1, stamp=self.stamp)

    def test_existing_granted_and_renewal_backfill_new_cases_and_unknown_pricing(self):
        granted, renewal, unknown, archived = (self.case(kind) for kind in ('590','500','485','590'))
        self.db.execute("UPDATE visa_cases SET status='Granted' WHERE id=?", (granted,))
        self.db.execute("UPDATE visa_cases SET application_type='Renewal Application' WHERE id=?", (renewal,))
        self.db.execute('UPDATE visa_cases SET archived_at=? WHERE id=?', (self.stamp,archived))
        self.activate()
        first = backfill_fees(self.db, 1, self.stamp)
        self.assertEqual({granted,renewal,unknown}, set(first))
        self.assertEqual(90000, first[granted]['net_cents'])
        self.assertEqual(90000, first[renewal]['net_cents'])
        self.assertEqual({unknown: None}, backfill_fees(self.db, 1, self.stamp))
        new = self.case('590')
        rows = {row['case_id']: row for row in fee_rows(self.db)}
        self.assertEqual(90000, rows[new]['outstanding_base_cents'])
        self.assertEqual('500 学生签证续签服务费', rows[renewal]['label'])
        self.assertIsNone(rows[unknown]['net_cents'])
        self.assertNotIn(archived, rows)
        self.assertEqual(0, self.db.execute('SELECT count(*) FROM revenue_payments').fetchone()[0])

    def test_original_currency_collection_with_evidence_and_replay(self):
        self.activate()
        self.case('590')
        fee, = fee_rows(self.db)
        proof = RevenueService(self.repo).register_document(
            'client_payment_evidence', 'proof.png', 'b'*64, 'image/png', 80, 'upload', 1, 'visa-proof',
        )
        payment = dict(fee_item_uid=fee['uid'],payment_method_code='alipay',actual_currency_code='CNY',
                       actual_amount_cents=449001,allocated_base_cents=90000,received_date='2026-12-12',
                       external_reference=None,evidence_document_uid=proof['uid'],actor_user_id=1,
                       actor_role='Admin',actor_has_revenue_access=False,idempotency_key='pay-visa')
        service = IndependentVisaPayments(self.repo)
        self.assertEqual(service.record_client_payment(**payment), service.record_client_payment(**payment))
        with self.assertRaisesRegex(ValueError, '不能超过'):
            service.record_client_payment(**dict(payment,idempotency_key='duplicate-visa'))
        row, = fee_rows(self.db)
        self.assertEqual(0, row['outstanding_base_cents'])
        self.assertEqual([{'received_date':'2026-12-12','amount_cents':449001,
                           'currency_code':'CNY','document_uid':proof['uid']}], row['payments'])
        self.assertEqual(1, self.db.execute('SELECT COUNT(*) FROM revenue_payments').fetchone()[0])
        self.assertEqual(4, self.db.execute('SELECT COUNT(*) FROM revenue_ledger_entries').fetchone()[0])
