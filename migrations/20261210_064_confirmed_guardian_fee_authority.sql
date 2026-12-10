-- A staff-confirmed intake binding supplements the immutable fee snapshot.
-- The receipt key identifies the command and the append-only audit verifies its result.
CREATE INDEX idx_revenue_audit_guardian_fee_bound
ON revenue_audit_events(aggregate_uid)
WHERE action='parent_guardian_fee_bound' AND aggregate_type='fee_item';

CREATE VIEW revenue_confirmed_guardian_fee_cases AS
SELECT f.id AS fee_item_id, cc.id AS commercial_case_id, v.id AS visa_case_id
FROM revenue_fee_items f
JOIN revenue_commercial_cases cc ON cc.id=f.commercial_case_id AND cc.student_id=f.student_id
JOIN revenue_rule_snapshots snap ON snap.id=f.rule_snapshot_id
JOIN json_each(snap.canonical_json,'$.items') item
JOIN revenue_idempotency_receipts binding
  ON binding.idempotency_key='parent-guardian-fee-binding:' || cc.application_cycle_id
 AND binding.command_type='parent_guardian_fee_bound' AND binding.aggregate_type='fee_item'
 AND binding.aggregate_uid=f.uid
JOIN visa_cases v ON v.id=json_extract(binding.result_json,'$.visa_case_id')
 AND v.student_id=cc.student_id AND v.application_cycle_id=cc.application_cycle_id
WHERE f.milestone_code='guardian-590' AND f.status<>'cancelled'
 AND json_array_length(snap.canonical_json,'$.items')=1
 AND json_type(item.value,'$.parent_guardian_intake')='object'
 AND json_extract(item.value,'$.contract_id') IS NULL
 AND json_extract(item.value,'$.visa_case_id') IS NULL
 AND json_extract(item.value,'$.application_cycle_id')=cc.application_cycle_id
 AND json_extract(item.value,'$.milestone_code')=f.milestone_code
 AND json_extract(item.value,'$.net_cents')=f.net_cents
 AND coalesce(json_extract(item.value,'$.gst_cents'),0)=f.gst_cents
 AND json_extract(binding.result_json,'$.aggregate_uid')=f.uid
 AND json_extract(binding.result_json,'$.student_id')=cc.student_id
 AND json_extract(binding.result_json,'$.application_cycle_id')=cc.application_cycle_id
 AND json_extract(binding.result_json,'$.confirmed_by')=binding.actor_user_id
 AND json_extract(binding.result_json,'$.confirmed_at')=binding.occurred_at
 AND v.archived_at IS NULL
 AND upper(coalesce(nullif(trim(v.visa_subclass),''),nullif(trim(v.case_type),''),
                    nullif(trim(v.visa_type),''),trim(v.visa_case_name)))
     IN ('590','590 GUARDIAN VISA','GUARDIAN VISA','STUDENT GUARDIAN VISA',
         'STUDENT GUARDIAN VISA (590)','陪读签证')
 AND EXISTS (
   SELECT 1 FROM revenue_audit_events audit
   WHERE audit.action='parent_guardian_fee_bound' AND audit.aggregate_type='fee_item'
     AND audit.aggregate_uid=f.uid AND audit.actor_user_id=binding.actor_user_id
     AND audit.occurred_at=binding.occurred_at AND audit.after_json=binding.result_json
 );

DROP TRIGGER revenue_fee_item_visa_links_validate;
CREATE TRIGGER revenue_fee_item_visa_links_validate BEFORE INSERT ON revenue_fee_item_visa_links
WHEN NOT EXISTS (
 SELECT 1 FROM revenue_fee_items f
 JOIN revenue_commercial_cases c ON c.id=NEW.commercial_case_id AND c.id=f.commercial_case_id
 JOIN visa_cases v ON v.id=NEW.visa_case_id AND v.student_id=c.student_id AND v.application_cycle_id=c.application_cycle_id
 JOIN revenue_rule_snapshots s ON s.id=f.rule_snapshot_id
 JOIN json_each(s.canonical_json,'$.items') i
 WHERE f.id=NEW.fee_item_id AND f.student_id=c.student_id AND f.status<>'cancelled'
 AND json_array_length(s.canonical_json,'$.items')=1
 AND json_extract(i.value,'$.contract_id') IS NULL
 AND (json_extract(i.value,'$.visa_case_id')=v.id OR EXISTS (
      SELECT 1 FROM revenue_confirmed_guardian_fee_cases confirmed
      WHERE confirmed.fee_item_id=f.id AND confirmed.visa_case_id=v.id
 ))
 AND json_extract(i.value,'$.application_cycle_id')=c.application_cycle_id
 AND json_extract(i.value,'$.milestone_code')=f.milestone_code
 AND json_extract(i.value,'$.net_cents')=f.net_cents
 AND coalesce(json_extract(i.value,'$.gst_cents'),0)=f.gst_cents
 AND f.milestone_code IN ('standalone-student-visa','student-visa-renewal','guardian-590','guardian-590-renewal','visitor-600')
)
BEGIN SELECT RAISE(ABORT,'Revenue Visa Fee Item student/cycle/snapshot mismatch'); END;

DROP TRIGGER revenue_client_payment_allocations_validate;
CREATE TRIGGER revenue_client_payment_allocations_validate BEFORE INSERT ON revenue_client_payment_allocations
WHEN NOT EXISTS (
 SELECT 1 FROM revenue_payments p
 JOIN revenue_payment_methods m ON m.id=p.payment_method_id
 JOIN revenue_payment_method_rule_versions r ON r.id=NEW.payment_method_rule_version_id AND r.payment_method_id=m.id
 JOIN revenue_fee_items fee ON fee.id=NEW.fee_item_id AND fee.billing_account_id=p.billing_account_id
 JOIN revenue_commercial_cases cc ON cc.id=fee.commercial_case_id AND cc.student_id=fee.student_id
 WHERE p.id=NEW.payment_id AND p.payment_direction='received' AND p.counterparty_kind='client'
 AND p.status='confirmed' AND fee.status<>'cancelled'
 AND m.method_code=NEW.method_code_snapshot AND r.gst_rate_basis_points=NEW.gst_rate_basis_points
 AND (EXISTS(SELECT 1 FROM revenue_fee_item_contract_links link JOIN contracts k ON k.id=link.contract_id
             WHERE link.fee_item_id=fee.id AND link.commercial_case_id=cc.id AND k.student_id=cc.student_id
             AND k.application_cycle_id=cc.application_cycle_id AND k.contract_status='FullyExecuted')
 OR EXISTS(SELECT 1 FROM revenue_fee_item_visa_links link WHERE link.fee_item_id=fee.id
 AND EXISTS (
 SELECT 1 FROM revenue_fee_items f
 JOIN revenue_commercial_cases c ON c.id=link.commercial_case_id AND c.id=f.commercial_case_id
 JOIN visa_cases v ON v.id=link.visa_case_id AND v.student_id=c.student_id AND v.application_cycle_id=c.application_cycle_id
 JOIN revenue_rule_snapshots s ON s.id=f.rule_snapshot_id
 JOIN json_each(s.canonical_json,'$.items') i
 WHERE f.id=link.fee_item_id AND f.student_id=c.student_id AND f.status<>'cancelled'
 AND json_array_length(s.canonical_json,'$.items')=1
 AND json_extract(i.value,'$.contract_id') IS NULL
 AND (json_extract(i.value,'$.visa_case_id')=v.id OR EXISTS (
      SELECT 1 FROM revenue_confirmed_guardian_fee_cases confirmed
      WHERE confirmed.fee_item_id=f.id AND confirmed.visa_case_id=v.id
 ))
 AND json_extract(i.value,'$.application_cycle_id')=c.application_cycle_id
 AND json_extract(i.value,'$.milestone_code')=f.milestone_code
 AND json_extract(i.value,'$.net_cents')=f.net_cents
 AND coalesce(json_extract(i.value,'$.gst_cents'),0)=f.gst_cents
 AND f.milestone_code IN ('standalone-student-visa','student-visa-renewal','guardian-590','guardian-590-renewal','visitor-600')
 AND v.archived_at IS NULL
 )))
)
BEGIN SELECT RAISE(ABORT,'Revenue client allocation authority mismatch'); END;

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
 AND (json_extract(rule.value,'$.visa_case_id')=v.id OR EXISTS (
      SELECT 1 FROM revenue_confirmed_guardian_fee_cases confirmed
      WHERE confirmed.fee_item_id=f.id AND confirmed.visa_case_id=v.id
 ))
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
