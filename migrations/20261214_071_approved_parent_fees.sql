-- Explicit one-off parent service fees. Never infer approval from an unbound visa.
CREATE VIEW revenue_approved_parent_fees AS
SELECT f.id AS fee_item_id, c.id AS commercial_case_id, p.id AS parent_id
FROM revenue_fee_items f
JOIN revenue_commercial_cases c ON c.id=f.commercial_case_id AND c.student_id=f.student_id
JOIN application_cycles cy ON cy.id=c.application_cycle_id AND cy.student_id=c.student_id
JOIN revenue_rule_snapshots s ON s.id=f.rule_snapshot_id AND s.rule_kind='fee'
JOIN json_each(s.canonical_json,'$.items') item
JOIN parents p ON p.student_id=f.student_id AND p.id=json_extract(item.value,'$.approved_parent_id')
JOIN revenue_idempotency_receipts r ON r.aggregate_uid=f.uid AND r.aggregate_type='fee_item'
 AND r.command_type='parent_service_fee_approved'
 AND r.idempotency_key='approved-parent-fee:' || cy.id || ':' || f.milestone_code
JOIN revenue_audit_events a ON a.aggregate_uid=f.uid AND a.aggregate_type=r.aggregate_type
 AND a.action=r.command_type AND a.actor_user_id=r.actor_user_id AND a.occurred_at=r.occurred_at
 AND a.after_json=r.result_json
WHERE f.milestone_code IN ('guardian-590','visitor-600') AND f.status<>'cancelled'
 AND s.source_rule_uid='approved-parent-service' AND s.created_by=r.actor_user_id
 AND f.currency_code='AUD' AND f.net_cents=90000 AND f.gst_cents=0 AND f.gross_cents=f.net_cents
 AND json_array_length(s.canonical_json,'$.items')=1
 AND json_extract(item.value,'$.application_cycle_id')=cy.id
 AND json_extract(item.value,'$.milestone_code')=f.milestone_code
 AND json_extract(item.value,'$.description')=f.description
 AND json_extract(item.value,'$.net_cents')=f.net_cents AND json_extract(item.value,'$.gst_cents')=0
 AND json_extract(item.value,'$.contract_id') IS NULL AND json_extract(item.value,'$.visa_case_id') IS NULL
 AND json_extract(r.result_json,'$.uid')=f.uid
 AND json_extract(r.result_json,'$.student_id')=f.student_id
 AND json_extract(r.result_json,'$.application_cycle_id')=cy.id
 AND json_extract(r.result_json,'$.parent_id')=p.id
 AND json_extract(r.result_json,'$.snapshot_id')=s.id
 AND EXISTS (SELECT 1 FROM revenue_billing_account_students b
             WHERE b.student_id=f.student_id AND b.billing_account_id=f.billing_account_id AND b.effective_to IS NULL)
 AND NOT EXISTS (SELECT 1 FROM revenue_fee_item_visa_links l WHERE l.fee_item_id=f.id)
 AND NOT EXISTS (SELECT 1 FROM revenue_fee_item_contract_links l WHERE l.fee_item_id=f.id);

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
 OR EXISTS(SELECT 1 FROM revenue_approved_parent_fees approved
              WHERE approved.fee_item_id=fee.id AND approved.commercial_case_id=cc.id)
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
