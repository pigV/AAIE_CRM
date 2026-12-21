-- Rollback only before any corrections or historical allocations are recorded.
CREATE TEMP TABLE independent_visa_history_rollback_guard (empty INTEGER NOT NULL CHECK(empty=1));
INSERT INTO independent_visa_history_rollback_guard
SELECT NOT EXISTS (SELECT 1 FROM revenue_independent_visa_fee_corrections)
   AND NOT EXISTS (SELECT 1 FROM revenue_independent_visa_historical_allocations);
DROP TABLE independent_visa_history_rollback_guard;
DROP TRIGGER independent_visa_allocation_validate;
DROP VIEW revenue_independent_visa_fee_balances;
DROP TABLE revenue_independent_visa_historical_allocations;
DROP TABLE revenue_independent_visa_fee_corrections;
CREATE TRIGGER independent_visa_allocation_validate BEFORE INSERT ON revenue_independent_visa_allocations
WHEN NOT EXISTS (
    SELECT 1 FROM revenue_independent_visa_fees f
    JOIN visa_cases v ON v.id=f.visa_case_id AND v.applicant_id=f.applicant_id AND v.visa_subclass=f.subclass
    JOIN revenue_payments p ON p.id=NEW.payment_id AND p.billing_account_id=f.billing_account_id
    JOIN revenue_payment_method_rule_versions r
      ON r.id=NEW.payment_method_rule_version_id AND r.payment_method_id=p.payment_method_id
    JOIN revenue_documents d ON d.id=p.evidence_document_id AND d.document_kind='client_payment_evidence'
    WHERE f.id=NEW.fee_id AND p.payment_direction='received' AND p.counterparty_kind='client'
      AND p.status='confirmed' AND p.confirmed_by=NEW.created_by
      AND v.student_id IS NULL AND v.application_cycle_id IS NULL AND v.archived_at IS NULL
      AND NEW.gst_cents=(NEW.allocated_base_cents*r.gst_rate_basis_points+5000)/10000
      AND ((p.currency_code='AUD' AND p.amount_cents=NEW.allocated_base_cents+NEW.gst_cents)
           OR (p.currency_code='CNY' AND NEW.gst_cents=0))
      AND NEW.allocated_base_cents+COALESCE((
          SELECT SUM(a.allocated_base_cents) FROM revenue_independent_visa_allocations a
          JOIN revenue_payments posted ON posted.id=a.payment_id AND posted.status='confirmed'
          WHERE a.fee_id=f.id
      ),0)<=f.net_cents
      AND NOT EXISTS (SELECT 1 FROM revenue_client_payment_allocations a WHERE a.payment_id=p.id)
)
BEGIN SELECT RAISE(ABORT,'Independent Visa payment authority mismatch'); END;

