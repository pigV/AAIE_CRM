"""The fee card opens an authorized, fee-scoped collection form in place."""
import unittest

from revenue.views import render_revenue_case_workbench


class InlineCollectionTests(unittest.TestCase):
    def data(self, **overrides):
        return dict(schema_version='revenue.v1', title='收费与佣金档案',
            sections=[dict(key='client_billing', title='客户收费', rows=[])],
            case=dict(uid='case-one', student_id='S-ONE'),
            can_record_client_payment=True,
            client_payment_action=dict(payment_action='/revenue/cases/case-one/billing/payment',
                payment_options=[dict(fee_item_uid='fee-one', label='服务费', outstanding_base_cents=220000)],
                payment_methods=[dict(code='cash', label='现金', currency_code='AUD', gst_rate_basis_points=0)]),
            client_billing_summary=[dict(fee_item_uid='fee-one', description='Client service fee',
                final_base_cents=220000, base_received_cents=0, gst_collected_cents=0,
                outstanding_base_cents=220000, add_payment_href='/revenue/cases/case-one/billing?item=fee-one')],
            **overrides)

    def test_button_expands_closed_form_in_fee_card_without_navigation(self):
        html = render_revenue_case_workbench(self.data(), 'csrf-one', 'token-one')
        self.assertIn('<details class="revenue-inline-collection">', html)
        self.assertIn('<summary class="revenue-primary-link">+ 添加收款记录</summary>', html)
        self.assertIn('action="/revenue/cases/case-one/billing/payment"', html)
        self.assertNotIn('href="/revenue/cases/case-one/billing?item=fee-one"', html)
        self.assertIn('value="fee-one" data-outstanding-base-cents="220000" selected', html)
        self.assertIn('name="payment_evidence"', html)
        self.assertIn('name="csrf" value="csrf-one"', html)
        self.assertIn('/assets/revenue-payment.js', html)

    def test_historical_review_remains_available_on_the_case_summary(self):
        data = self.data(historical_collections=[
            dict(status="draft", claimed_received=False, service_kind="client_service",
                 agreed_aud_cents=None, actual_cents=538632, currency_code="CNY")
        ])
        self.assertIn("打开历史收款核对", render_revenue_case_workbench(data))
        data["sections"].append(dict(key="invoice_payment_receipt", title="收款和收据", rows=[]))
        html = render_revenue_case_workbench(data)
        self.assertIn("5,386.32", html)
        self.assertNotIn("打开历史收款核对", html)

    def test_extra_history_action_is_distinct_from_fee_payment(self):
        entry = dict(available=True, cycles=[dict(id=1, cycle_type="initial", status="active")],
                     rows=[], student_id="TEST-STUDENT")
        data = self.data(collection_entry=entry, can_record_historical_receipts=True)
        html = render_revenue_case_workbench(data, "csrf", "token")
        self.assertIn("+ 添加收款记录", html)
        self.assertEqual(html.count("添加收款记录（补录其他历史收款）"), 1)
        self.assertEqual(html.count('action="/revenue/historical/save"'), 1)
        data["can_record_historical_receipts"] = False
        self.assertNotIn("补录其他历史收款", render_revenue_case_workbench(data, "csrf", "token"))

    def test_fee_correction_is_case_scoped_and_admin_only(self):
        data = self.data(can_correct_university_fee=True)
        data["client_billing_summary"][0]["can_correct_service_fee"] = True
        html = render_revenue_case_workbench(data, "csrf", "key")
        self.assertIn('action="/revenue/cases/case-one/billing/correct-service-fee"', html)
        self.assertIn('name="expected_base_cents" value="220000"', html)
        self.assertNotIn("/billing/correct-service-fee", render_revenue_case_workbench(data, mobile=True))
        data["can_correct_university_fee"] = False
        self.assertNotIn("/billing/correct-service-fee", render_revenue_case_workbench(data))

    def test_mobile_and_revoked_permission_do_not_offer_collection(self):
        data = self.data()
        for mobile, allowed in [(True, True), (False, False)]:
            data['can_record_client_payment'] = allowed
            html = render_revenue_case_workbench(data, mobile=mobile)
            self.assertNotIn('data-revenue-payment-form', html)
            self.assertNotIn('+ 添加收款记录', html)

    def test_settled_or_unverified_fee_has_no_collection_form(self):
        data = self.data()
        for pending, outstanding in [(False, 0), (True, 220000)]:
            data['client_billing_summary'][0].update(allocation_pending=pending,
                                                     outstanding_base_cents=outstanding)
            self.assertNotIn('data-revenue-payment-form', render_revenue_case_workbench(data))

    def test_each_form_is_locked_to_its_own_fee(self):
        data = self.data()
        data['client_payment_action']['payment_options'].append(dict(
            fee_item_uid='fee-two', label='另一个收费项目', outstanding_base_cents=90000))
        html = render_revenue_case_workbench(data)
        self.assertNotIn('<option value="fee-two"', html)

    def test_multiple_cards_have_distinct_submission_keys(self):
        data = self.data()
        data['client_payment_action']['payment_options'].append(dict(
            fee_item_uid='fee-two', label='另一个收费项目', outstanding_base_cents=90000))
        data['client_billing_summary'].append({**data['client_billing_summary'][0],
            'fee_item_uid': 'fee-two', 'outstanding_base_cents': 90000})
        html = render_revenue_case_workbench(data, 'csrf', 'token')
        self.assertIn('revenue-ui:token:client-payment-fee-one', html)
        self.assertIn('revenue-ui:token:client-payment-fee-two', html)

    def test_form_keeps_cny_method_with_nonoverlapping_payment_rules(self):
        from tests.test_revenue_client_payment_v1 import RevenueClientPaymentV1Tests
        from revenue.workbench import RevenueWorkbench

        fixture = RevenueClientPaymentV1Tests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        connection = fixture.connection
        connection.execute("""
            INSERT INTO revenue_payment_method_rule_versions(
                uid,payment_method_id,effective_from,effective_to,gst_rate_basis_points,
                surcharge_basis_points,status,created_at
            ) VALUES('test-alipay-2025',1,'2025-11-04','2025-12-31',0,0,'active','2026-09-01')
        """)
        data = RevenueWorkbench(connection).load("case-1")
        methods = data["client_payment_action"]["payment_methods"]
        self.assertEqual(
            [{"code": "alipay", "label": "支付宝", "currency_code": "CNY", "gst_rate_basis_points": 0}],
            [method for method in methods if method["code"] == "alipay"],
        )
        connection.execute("UPDATE revenue_payment_method_rule_versions SET effective_to='2026-01-01' WHERE uid='test-alipay-2025'")
        data = RevenueWorkbench(connection).load("case-1")
        self.assertNotIn("alipay", [row["code"] for row in data["client_payment_action"]["payment_methods"]])

    def test_workbench_loads_existing_methods_and_case_scoped_payment_options(self):
        from tests.test_revenue_client_payment_v1 import RevenueClientPaymentV1Tests
        from revenue.workbench import RevenueWorkbench
        fixture = RevenueClientPaymentV1Tests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        action = RevenueWorkbench(fixture.connection).load('case-1')['client_payment_action']
        self.assertEqual('/revenue/cases/case-1/billing/payment', action['payment_action'])
        self.assertEqual(['fee-1'], [row['fee_item_uid'] for row in action['payment_options']])
        self.assertIn('cash', [row['code'] for row in action['payment_methods']])


if __name__ == '__main__':
    unittest.main()
