INSERT INTO revenue_payment_methods(uid,method_code,display_name,status)
VALUES ('payment-method-2026-cn_personal_account','cn_personal_account','国内私人账户','active')
ON CONFLICT(uid) DO UPDATE SET status='active';
INSERT INTO revenue_payment_method_rule_versions(
    uid,payment_method_id,effective_from,gst_rate_basis_points,surcharge_basis_points,status,created_at
)
SELECT 'payment-method-rule-2026-cn_personal_account-v1',m.id,'2026-01-01',0,0,'active',
       strftime('%Y-%m-%dT%H:%M:%SZ','now')
FROM revenue_payment_methods m WHERE m.uid='payment-method-2026-cn_personal_account'
ON CONFLICT(uid) DO NOTHING;
DROP TRIGGER revenue_visa_receipt_snapshots_validate;
CREATE TRIGGER revenue_visa_receipt_snapshots_validate BEFORE INSERT ON revenue_visa_receipt_snapshots
WHEN NOT EXISTS (
 SELECT 1 FROM revenue_receipts r JOIN revenue_payments p ON p.id=r.payment_id
 JOIN revenue_client_payment_allocations a ON a.payment_id=p.id
 JOIN revenue_fee_items f ON f.id=a.fee_item_id
 JOIN revenue_rule_snapshots rules ON rules.id=f.rule_snapshot_id
 JOIN json_each(rules.canonical_json,'$.items') rule
 JOIN revenue_commercial_cases c ON c.id=f.commercial_case_id AND c.student_id=f.student_id
 JOIN revenue_fee_item_visa_links l ON l.fee_item_id=f.id AND l.commercial_case_id=c.id
 JOIN visa_cases v ON v.id=l.visa_case_id AND v.student_id=c.student_id AND v.application_cycle_id=c.application_cycle_id
 WHERE r.id=NEW.receipt_id AND r.receipt_number=NEW.receipt_number
 AND r.amount_cents=p.amount_cents AND r.currency_code=p.currency_code
 AND p.payment_direction='received' AND p.counterparty_kind='client' AND p.status='confirmed'
 AND p.billing_account_id=f.billing_account_id
 AND ((a.method_code_snapshot IN ('alipay','wechat','cn_personal_account') AND p.currency_code='CNY')
      OR (a.method_code_snapshot IN ('au_personal_account','au_company_account')
          AND p.currency_code='AUD' AND p.amount_cents=a.gross_charge_aud_cents))
 AND f.status<>'cancelled' AND f.currency_code='AUD'
 AND json_array_length(rules.canonical_json,'$.items')=1
 AND json_extract(rule.value,'$.visa_case_id')=v.id
 AND json_extract(rule.value,'$.application_cycle_id')=c.application_cycle_id
 AND json_extract(rule.value,'$.milestone_code')=f.milestone_code
 AND json_extract(rule.value,'$.net_cents')=f.net_cents
 AND coalesce(json_extract(rule.value,'$.gst_cents'),0)=f.gst_cents
 AND json_extract(rule.value,'$.contract_id') IS NULL
 AND f.milestone_code IN ('standalone-student-visa','student-visa-renewal','guardian-590','guardian-590-renewal','visitor-600')
 AND NEW.visa_case_reference='VISA-' || v.id
 AND NEW.fee_item_id=f.id AND NEW.visa_case_id=v.id AND NEW.application_cycle_id=c.application_cycle_id
 AND NEW.student_number=c.student_id AND NEW.applicant_name=v.applicant_name
 AND v.archived_at IS NULL
 AND NEW.actual_amount_cents=p.amount_cents AND NEW.actual_currency_code=p.currency_code
 AND NEW.allocated_base_cents=a.allocated_base_cents AND NEW.gst_cents=a.gst_cents
 AND NEW.gross_charge_aud_cents=a.gross_charge_aud_cents AND NEW.payment_date=p.received_date
 AND NEW.payment_method_code=a.method_code_snapshot
 AND NOT EXISTS(SELECT 1 FROM revenue_receipt_snapshots old WHERE old.receipt_id=r.id)
)
BEGIN SELECT RAISE(ABORT,'Visa Receipt snapshot authority mismatch'); END;
