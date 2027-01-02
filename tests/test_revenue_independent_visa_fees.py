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
            CREATE TABLE visa_case_related_cases(visa_case_id INTEGER,related_visa_case_id INTEGER);
        """)
        self.db.executescript((MIGRATIONS / '20261215_072_independent_visa_fees.sql').read_text())
        self.db.executescript((MIGRATIONS / '20261221_075_independent_visa_historical_collections.sql').read_text())
        FeeRuleAuthorityService(self.repo).initialize_2026(
            actor_user_id=1, actor_role='Admin', idempotency_key='initialize-visa-rule-test',
        )

    def test_guardian_backfill_previews_only_and_checks_admin_and_reason(self):
        from revenue.approved_visa_fees import guardian_fee_backfill

        self.db.executescript("""
            ALTER TABLE students ADD COLUMN deleted_at TEXT;
            ALTER TABLE students ADD COLUMN form_data_json TEXT;
            CREATE TABLE parents(id INTEGER, student_id TEXT, parent_type TEXT,
                                 passport_first_name TEXT, passport_last_name TEXT);
            INSERT INTO parents VALUES(11,'S-REVENUE','mother','Test','Guardian');
        """)
        self.db.execute("UPDATE students SET form_data_json=? WHERE student_id='S-REVENUE'",
                        ('{"requires_parent_accompaniment":"是","accompanying_person_relationship":"母亲"}',))
        self.db.commit()
        before = self.db.total_changes
        with self.assertRaises(PermissionError):
            guardian_fee_backfill(self.repo, actor=999, reason="test")
        with self.assertRaises(ValueError):
            guardian_fee_backfill(self.repo, actor=1, reason="", apply=True)
        rows = guardian_fee_backfill(self.repo, actor=1, reason="preview")
        self.assertEqual([(r["cycle_id"], r["status"], r["net_cents"]) for r in rows],
                         [(100, "eligible", 90000)])
        self.assertEqual(self.db.total_changes, before)

    def activate(self):
        self.db.execute("""INSERT INTO revenue_module_state(id,status,cutover_at,activated_by,updated_at)
            VALUES(1,'active','2026-01-01',1,?) ON CONFLICT(id) DO UPDATE SET
            status='active',cutover_at=excluded.cutover_at""", (self.stamp,))
        self.db.commit()

    def case(self, subclass, application_type=None):
        applicant = create_applicant(self.db, name='Fixture Visa Applicant', email='', actor_id=1, stamp=self.stamp)
        return create_case(self.db, applicant_id=applicant, subclass=subclass, actor_id=1, stamp=self.stamp,
                           application_type=application_type)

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

    def test_approved_void_excludes_only_one_archived_unpaid_fee(self):
        from revenue.approved_independent_visa_history import correct_fee, void_archived_unpaid_fee
        from revenue.independent_visa_fees import directory_cases, ensure_fee

        self.activate()
        void_case = self.case('590')
        keep_case = self.case('590')
        rows = {row['case_id']: row for row in fee_rows(self.db)}
        uid = rows[void_case]['uid']
        request = dict(actor=1, case_id=void_case, fee_uid=uid, expected_cents=90000,
                       reason='Erroneous archived case charge')
        with self.assertRaisesRegex(ValueError, '归档状态'):
            void_archived_unpaid_fee(self.repo, **request)
        self.db.execute('UPDATE visa_cases SET archived_at=? WHERE id IN (?,?)',
                        (self.stamp, void_case, keep_case))
        self.db.commit()
        with self.assertRaises(PermissionError):
            void_archived_unpaid_fee(self.repo, **dict(request, actor=99999))
        with self.assertRaisesRegex(ValueError, '收费金额'):
            void_archived_unpaid_fee(self.repo, **dict(request, expected_cents=10000))
        self.assertEqual(void_archived_unpaid_fee(self.repo, **request),
                         void_archived_unpaid_fee(self.repo, **request))
        self.assertEqual([keep_case], directory_cases(self.db, 'closed', ''))
        self.assertEqual([keep_case], [row['case_id'] for row in fee_rows(self.db)])
        self.assertEqual([], fee_rows(self.db, ids=[void_case]))
        self.assertEqual(2, self.db.execute('SELECT count(*) FROM revenue_independent_visa_fees').fetchone()[0])

        self.db.execute('UPDATE visa_cases SET archived_at=NULL WHERE id=?', (void_case,))
        self.db.commit()
        self.assertIsNone(ensure_fee(self.db, void_case, 1, self.stamp))
        self.assertNotIn(void_case, directory_cases(self.db, 'open', ''))
        with self.assertRaisesRegex(ValueError, '收费金额'):
            correct_fee(self.repo, actor=1, case_id=void_case, expected_cents=90000, new_cents=45000,
                        reason='Voided charges cannot be repriced', idempotency_key='voided-reprice')
        with self.assertRaisesRegex(ValueError, '归属已变更'):
            IndependentVisaPayments(self.repo).record_client_payment(
                fee_item_uid=uid, payment_method_code='alipay', actual_currency_code='CNY',
                actual_amount_cents=4999, allocated_base_cents=1000, received_date='2026-12-12',
                external_reference=None, evidence_document_uid=None, actor_user_id=1,
                actor_role='Admin', actor_has_revenue_access=False, idempotency_key='voided-payment',
            )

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

    def test_partial_visa_collection_uses_one_balance_in_billing_and_dashboard(self):
        from revenue.read_models import RevenueReadModels

        self.activate()
        self.db.executescript((MIGRATIONS / '20261126_059_client_refunds.sql').read_text())
        self.case('590')
        fee, = fee_rows(self.db)
        for i, date in enumerate(('2026-12-11', '2026-12-12'), 1):
            proof = RevenueService(self.repo).register_document(
                'client_payment_evidence', f'partial-{i}.png', str(i)*64, 'image/png', 80,
                'upload', 1, f'partial-proof-{i}',
            )
            IndependentVisaPayments(self.repo).record_client_payment(
                fee_item_uid=fee['uid'], payment_method_code='alipay', actual_currency_code='CNY',
                actual_amount_cents=99000, allocated_base_cents=20000, received_date=date,
                external_reference=None, evidence_document_uid=proof['uid'], actor_user_id=1,
                actor_role='Admin', actor_has_revenue_access=False, idempotency_key=f'partial-payment-{i}',
            )
        model = RevenueReadModels(self.db)
        page = model.workspace('billing', {'filter':'outstanding', 'cash_start':'2026-12-12', 'cash_end':'2026-12-12'})
        row, = page['rows']
        self.assertEqual(50000, row['outstanding_base_cents'])
        self.assertEqual(50000, model.dashboard()['client_receivable_cents'])
        self.assertEqual(1, next(card['count'] for card in page['coverage_cards'] if card['label'] == '待收收费项目'))
        net, = page['cash_summary']['rows']
        self.assertEqual(('CNY',99000), (net['currency_code'],net['net_actual_cents']))
        self.assertEqual([{'currency_code':'CNY','amount_cents':99000}], row['net_actual_receipts'])

    def test_embassy_collection_keeps_one_original_receipt_and_excludes_it_from_service_amount(self):
        from revenue.approved_independent_visa_history import classify_embassy_collection
        from revenue.independent_visa_views import render
        from revenue.read_models import RevenueReadModels
        from revenue.views import render_revenue_workspace_page
        from revenue.visitor_fee_activation import activate_visitor_600

        self.db.executescript((MIGRATIONS / '20261126_059_client_refunds.sql').read_text())
        self.activate()
        activate_visitor_600(self.db, actor_user_id=1, actor_role='Admin',
                             effective_from='2026-01-01', idempotency_key='enable-visitor')
        case = self.case('600')
        self.db.execute("UPDATE visa_applicants SET name='Fixture Visa Customer'")
        self.db.commit()
        fee, = fee_rows(self.db)
        proof = RevenueService(self.repo).register_document(
            'client_payment_evidence', 'fixture.png', 'a'*64, 'image/png', 100, 'upload', 1, 'split-proof',
        )
        recorded = IndependentVisaPayments(self.repo).record_client_payment(
            fee_item_uid=fee['uid'], payment_method_code='alipay', actual_currency_code='CNY',
            actual_amount_cents=446800, allocated_base_cents=90000, received_date='2026-12-12',
            external_reference=None, evidence_document_uid=proof['uid'], actor_user_id=1, actor_role='Admin',
            actor_has_revenue_access=False, idempotency_key='split-payment',
        )
        tables = ('revenue_payments', 'revenue_independent_visa_fees', 'revenue_independent_visa_allocations',
                  'revenue_ledger_entries', 'revenue_documents')
        before = {table: self.db.execute('SELECT * FROM ' + table + ' ORDER BY rowid').fetchall() for table in tables}
        request = dict(actor=1, case_id=case, fee_uid=fee['uid'], payment_uid=recorded['uid'],
                       service_cents=70000, embassy_cents=20000, original_currency='CNY',
                       original_amount_cents=446800, evidence_document_id=proof['id'], reason='Confirmed split')
        with self.assertRaises(PermissionError):
            classify_embassy_collection(self.repo, **dict(request, actor=999))
        with self.assertRaisesRegex(ValueError, '原收款'):
            classify_embassy_collection(self.repo, **dict(request, original_amount_cents=446799))
        saved = classify_embassy_collection(self.repo, **request)
        self.assertEqual(saved, classify_embassy_collection(self.repo, **request))
        self.assertEqual(1, self.db.execute(
            "SELECT count(*) FROM revenue_idempotency_receipts WHERE command_type='independent_visa_embassy_collection_classified'"
        ).fetchone()[0])
        for table, rows in before.items():
            self.assertEqual(rows, self.db.execute('SELECT * FROM ' + table + ' ORDER BY rowid').fetchall())

        fee, = fee_rows(self.db)
        self.assertEqual((70000, 20000, 0), (fee['net_cents'], fee['embassy_collection_cents'], fee['outstanding_base_cents']))
        self.assertEqual(446800, fee['payments'][0]['amount_cents'])
        visa = render([fee], [], 'csrf', 'token', can_record=True)
        for text in ('使馆代收', '$700.00', '$200.00', '¥4,468.00', proof['uid']):
            self.assertIn(text, visa)
        report = RevenueReadModels(self.db).workspace('billing', {'filter': 'settled',
            'cash_start': '2026-12-12', 'cash_end': '2026-12-12'})
        row, = report['rows']
        self.assertEqual(('Fixture Visa Customer', 70000, 20000), (
            row['student_name'], row['base_received_cents'], row['embassy_collection_cents'],
        ))
        actual, = row['actual_receipts']
        self.assertEqual({'currency_code': 'CNY', 'amount_cents': 446800}, actual)
        self.assertEqual([actual], row['net_actual_receipts'])
        cash, = report['cash_summary']['rows']
        self.assertEqual((446800, 70000, 20000), (
            cash['received_actual_cents'], cash['net_base_cents'], cash['embassy_collection_cents'],
        ))
        for mobile in (False, True):
            billing = render_revenue_workspace_page(report, 'csrf', mobile=mobile)
            for text in ('Fixture Visa Customer', '使馆代收', '$700.00', '$200.00', '¥4,468.00'):
                self.assertIn(text, billing)

    def test_billing_lists_only_assigned_history_and_deduplicates_the_same_visa_receipt(self):
        from revenue.read_models import RevenueReadModels

        self.db.executescript((MIGRATIONS / '20261123_053_historical_client_receipts.sql').read_text())
        self.db.executescript((MIGRATIONS / '20261126_059_client_refunds.sql').read_text())
        self.activate()
        self.case('500')
        fee, = fee_rows(self.db)
        service = RevenueService(self.repo)
        commercial_case = service.open_case(100, 1, 'historical-fixture-case')
        proof = service.register_document(
            'client_payment_evidence', 'proof.png', 'c'*64, 'image/png', 100, 'upload', 1, 'shared-proof',
        )
        shared = IndependentVisaPayments(self.repo).record_client_payment(
            fee_item_uid=fee['uid'], payment_method_code='alipay', actual_currency_code='CNY',
            actual_amount_cents=446800, allocated_base_cents=90000, received_date='2026-12-12',
            external_reference=None, evidence_document_uid=proof['uid'], actor_user_id=1, actor_role='Admin',
            actor_has_revenue_access=False, idempotency_key='shared-visa',
        )
        assigned, unassigned = [
            self.db.execute("""
                INSERT INTO revenue_payments(uid,payment_direction,counterparty_kind,received_date,amount_cents,
                    allocated_cents,currency_code,status,confirmed_by,confirmed_at)
                VALUES(?,'received','client','2026-12-12',55000,0,'AUD','confirmed',1,?)
            """, (f'history-payment-{kind}', self.stamp)).lastrowid
            for kind in ('assigned', 'unassigned')
        ]
        for kind, payment, currency, amount, settled in (
            ('student_visa', self.repo.require_by_uid('revenue_payments', shared['uid'])['id'], 'CNY', 446800, 90000),
            ('client_service', assigned, 'AUD', 55000, 50000),
        ):
            self.db.execute("""
                INSERT INTO revenue_historical_receipts(uid,student_id,application_cycle_id,service_kind,status,revision,
                    claimed_received,agreed_aud_cents,actual_cents,currency_code,settled_aud_cents,received_date,
                    contract_state,source_note,payment_id,commercial_case_id,created_by,created_at,updated_by,updated_at)
                VALUES(?,'S-REVENUE',100,?,'confirmed',1,1,?,?,?,?,'2026-12-12','documented','Fixture',?,?,1,?,1,?)
            """, (f'history-{kind}', kind, settled, amount, currency, settled, payment,
                  commercial_case['id'], self.stamp, self.stamp))
        self.db.commit()

        page = RevenueReadModels(self.db).workspace('billing', {'filter': 'settled'})
        self.assertEqual({fee['uid'], 'history-client_service'}, {row['uid'] for row in page['rows']})
        cash = {row['currency_code']: row['received_actual_cents'] for row in page['cash_summary']['rows']}
        self.assertEqual({'AUD': 50000, 'CNY': 446800}, cash)
        self.assertEqual(1, self.db.execute('SELECT count(*) FROM revenue_payments WHERE id=?', (unassigned,)).fetchone()[0])

    def test_billing_includes_paid_historical_refund_with_unknown_aud_split(self):
        from revenue.client_refunds import ClientRefundService
        from revenue.read_models import RevenueReadModels

        self.db.executescript((MIGRATIONS / '20261123_053_historical_client_receipts.sql').read_text())
        self.db.executescript((MIGRATIONS / '20261126_059_client_refunds.sql').read_text())
        service = RevenueService(self.repo)
        case = service.open_case(100, 1, 'historical-refund-case')
        proof = service.register_document(
            'client_refund_evidence', 'refund.png', 'f'*64, 'image/png', 100, 'upload', 1, 'history-refund-proof',
        )
        payment_id = self.db.execute("""
            INSERT INTO revenue_payments(uid,payment_direction,counterparty_kind,received_date,amount_cents,
                allocated_cents,currency_code,status,confirmed_by,confirmed_at,external_reference)
            VALUES('history-refund-payment','received','client','2026-10-02',1137300,0,'CNY','confirmed',1,?,
                'history-refund-receipt')
        """, (self.stamp,)).lastrowid
        self.db.execute("""
            INSERT INTO revenue_historical_receipts(uid,student_id,application_cycle_id,service_kind,status,revision,
                claimed_received,actual_cents,currency_code,received_date,
                contract_state,source_note,payment_id,commercial_case_id,created_by,created_at,updated_by,updated_at)
            VALUES('history-refund-receipt','S-REVENUE',100,'client_service','confirmed',1,1,1137300,'CNY','2026-10-02',
                'documented','Fixture',?,?,1,?,1,?)
        """, (payment_id, case['id'], self.stamp, self.stamp))
        self.db.commit()
        ClientRefundService(self.repo).record_historical(
            payment_uid='history-refund-payment', case_uid=case['uid'], actual_amount_cents=1066536,
            refunded_at='2026-11-13', reason='Fixture', evidence_document_uid=proof['uid'],
            actor_user_id=1, actor_role='Admin', idempotency_key='history-refund',
        )
        model = RevenueReadModels(self.db)
        for start, expected in (('2026-10-02', 70764), ('2026-11-13', -1066536)):
            page = model.workspace('billing', {'cash_start': start, 'cash_end': '2026-11-13'})
            row, = page['rows']
            self.assertEqual('history-refund-receipt', row['uid'])
            self.assertEqual([{'currency_code': 'CNY', 'amount_cents': expected}], row['net_actual_receipts'])
            cash, = page['cash_summary']['rows']
            self.assertEqual(expected, cash['net_actual_cents'])
            self.assertTrue(cash['components_pending'])
            self.assertEqual(0, cash['net_base_cents'])

    def test_directory_search_visitor_and_draft_charges(self):
        from revenue.read_models import RevenueReadModels
        from revenue.views import render_revenue_workspace_page
        self.activate()
        from revenue.visitor_fee_activation import activate_visitor_600
        activate_visitor_600(self.db, actor_user_id=1, actor_role='Admin',
                             effective_from='2026-01-01', idempotency_key='enable-visitor')
        ids = [self.case(kind) for kind in ('500', '590', '600')]
        self.assertEqual('Visitor Visa', self.db.execute(
            'SELECT case_type FROM visa_cases WHERE id=?', (ids[-1],)).fetchone()[0])
        for surface in ('desktop','mobile'):
            model = RevenueReadModels(self.db, case_surface=surface)
            data = model.workspace('cases', {'q':'fixture visa applicant'})
            self.assertEqual(3, data['pagination']['total'])
            self.assertEqual([None]*3, [row['student_id'] for row in data['rows']])
            html = render_revenue_workspace_page(data, 'csrf', mobile=surface=='mobile')
            self.assertIn('600 旅游签证服务费', html)
            self.assertTrue(all(row['visa_fee']['net_cents']==90000 for row in data['rows']))
            for cid in ids:
                self.assertIn(f'/revenue/visa-fees#visa-fee-{cid}', html)
            self.assertEqual([], model.workspace('cases', {'q':'Fixture%', 'filter':'open'})['rows'])
            self.assertEqual([], model.workspace('cases', {'q':'Fixture', 'filter':'closed'})['rows'])
        self.assertEqual(3, len(fee_rows(self.db)))
        self.assertEqual({}, backfill_fees(self.db, 1, self.stamp))

    def test_audited_directory_exclusion_leaves_student_available(self):
        from revenue.read_models import RevenueReadModels
        model = RevenueReadModels(self.db)
        sid = 'S-REVENUE'
        for state in ('hidden', 'restored'):
            self.repo.command(idempotency_key='directory:'+state, command_type='directory_'+state,
                aggregate_type='revenue_directory', actor_user_id=1,
                payload={'student':sid}, operation=lambda:dict(uid=sid))
            page = model.workspace('cases', dict(q=sid, student=sid))
            self.assertTrue(model.visibility.is_student_visible(sid))
            self.assertEqual(state == 'restored', bool(page['rows']))
            self.assertEqual(state == 'restored', page['student_detail']['state']=='found')

    def test_historical_transfer_preserves_original_amount_and_settles_related_fees_once(self):
        from revenue.approved_independent_visa_history import correct_fee, record_historical_transfer
        from revenue.independent_visa_views import render

        self.activate()
        student = self.case('500', 'Renewal Application')
        guardian = self.case('590', 'Renewal Application')
        for case_id in (student, guardian):
            correct_fee(self.repo, actor=1, case_id=case_id, expected_cents=90000, new_cents=70000,
                        reason='Approved renewal discount', idempotency_key=f'correct-{case_id}')
        proof = RevenueService(self.repo).register_document(
            'client_payment_evidence', 'proof.jpg', 'a'*64, 'image/jpeg', 100, 'upload', 1, 'historical-proof',
        )
        transfer = dict(actor=1, primary_case_id=student, allocations={student: 70000, guardian: 70000},
                        total_cents=430000, received_date='2024-08-21', reference='osko-fixture',
                        document_uid=proof['uid'], idempotency_key='historical-transfer')
        with self.assertRaisesRegex(ValueError, '关联'):
            record_historical_transfer(self.repo, **transfer)
        self.assertEqual(0, self.db.execute('SELECT COUNT(*) FROM revenue_payments').fetchone()[0])
        self.db.execute('INSERT INTO visa_case_related_cases VALUES(?,?)', (guardian, student))
        self.db.commit()
        result = record_historical_transfer(self.repo, **transfer)
        self.assertEqual(result, record_historical_transfer(self.repo, **transfer))
        self.assertEqual((430000, 140000, 290000), tuple(result[key] for key in
                         ('total_cents', 'allocated_cents', 'unallocated_cents')))
        with self.assertRaisesRegex(ValueError, '已登记'):
            record_historical_transfer(self.repo, **dict(transfer, idempotency_key='other-transfer'))
        self.assertEqual(1, self.db.execute('SELECT COUNT(*) FROM revenue_payments').fetchone()[0])
        self.assertEqual([90000, 90000], [row[0] for row in self.db.execute(
            'SELECT net_cents FROM revenue_independent_visa_fees ORDER BY id')])
        rows = fee_rows(self.db)
        for row in rows:
            self.assertEqual((70000, 70000, 0), tuple(row[key] for key in
                             ('net_cents', 'received_cents', 'outstanding_base_cents')))
            self.assertEqual(70000, row['payments'][0]['amount_cents'])
            self.assertEqual(430000, row['payments'][0]['original_transfer_cents'])
            self.assertEqual(proof['uid'], row['payments'][0]['document_uid'])
        self.assertEqual({'500 学生签证续签服务费','590 陪读签证续签服务费'}, {row['label'] for row in rows})
        html = render(rows, [], 'csrf', 'token', can_record=True)
        self.assertEqual(2, html.count('已收齐'))
        from revenue.read_models import RevenueReadModels

        self.db.executescript((MIGRATIONS / '20261126_059_client_refunds.sql').read_text())
        unpaid = self.case('590')
        model = RevenueReadModels(self.db)
        report = model.workspace('billing', {'filter': 'settled',
            'cash_start': '2024-08-21', 'cash_end': '2024-08-21'})
        self.assertEqual(2, len(report['rows']))
        self.assertNotIn(f'/revenue/visa-fees#visa-fee-{unpaid}', {row['href'] for row in report['rows']})
        self.assertEqual([70000, 70000], [row['actual_receipts'][0]['amount_cents'] for row in report['rows']])
        cash, = report['cash_summary']['rows']
        self.assertEqual(140000, cash['received_actual_cents'])
        self.assertEqual([], model.workspace('billing', {'filter': 'outstanding'})['rows'])
        self.assertEqual(2, html.count('整笔未分配 AUD $2,900.00'))
        self.assertEqual(2, html.count('原始转账 AUD $4,300.00'))
        self.assertNotIn('添加收款记录', html)
        with self.assertRaisesRegex(ValueError, '不能超过'):
            IndependentVisaPayments(self.repo).record_client_payment(
                fee_item_uid=rows[0]['uid'], payment_method_code='au_personal_account', actual_currency_code='AUD',
                actual_amount_cents=1, allocated_base_cents=1, received_date='2026-12-15', external_reference=None,
                evidence_document_uid=proof['uid'], actor_user_id=1, actor_role='Admin', actor_has_revenue_access=False,
                idempotency_key='over-collected')
        with self.assertRaisesRegex(ValueError, '已收金额'):
            correct_fee(self.repo, actor=1, case_id=student, expected_cents=70000, new_cents=69999,
                        reason='Invalid adjustment below amount received', idempotency_key='invalid-reduction')
