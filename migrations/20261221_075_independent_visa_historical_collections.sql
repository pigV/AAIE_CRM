-- Preserve the original rate snapshot and append case-specific corrections.
CREATE TABLE revenue_independent_visa_fee_corrections (
    id INTEGER PRIMARY KEY,
    fee_id INTEGER NOT NULL REFERENCES revenue_independent_visa_fees(id) ON DELETE RESTRICT,
    previous_net_cents INTEGER NOT NULL CHECK(previous_net_cents>0),
    net_cents INTEGER NOT NULL CHECK(net_cents>0 AND net_cents<>previous_net_cents),
    reason TEXT NOT NULL CHECK(length(trim(reason))>0),
    created_by INTEGER NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
    created_at TEXT NOT NULL
);
CREATE INDEX independent_visa_fee_corrections_fee_idx ON revenue_independent_visa_fee_corrections(fee_id,id);

CREATE TABLE revenue_independent_visa_historical_allocations (
    payment_id INTEGER NOT NULL REFERENCES revenue_payments(id) ON DELETE RESTRICT,
    fee_id INTEGER NOT NULL REFERENCES revenue_independent_visa_fees(id) ON DELETE RESTRICT,
    allocated_base_cents INTEGER NOT NULL CHECK(allocated_base_cents>0),
    created_by INTEGER NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
    created_at TEXT NOT NULL,
    PRIMARY KEY(payment_id,fee_id)
);
CREATE INDEX independent_visa_historical_allocations_fee_idx ON revenue_independent_visa_historical_allocations(fee_id);

CREATE VIEW revenue_independent_visa_fee_balances AS
SELECT f.id AS fee_id,
    COALESCE((SELECT c.net_cents FROM revenue_independent_visa_fee_corrections c
              WHERE c.fee_id=f.id ORDER BY c.id DESC LIMIT 1),f.net_cents) AS net_cents,
    COALESCE((SELECT SUM(a.allocated_base_cents) FROM revenue_independent_visa_allocations a
              JOIN revenue_payments p ON p.id=a.payment_id AND p.status='confirmed' WHERE a.fee_id=f.id),0)
    + COALESCE((SELECT SUM(a.allocated_base_cents) FROM revenue_independent_visa_historical_allocations a
                JOIN revenue_payments p ON p.id=a.payment_id AND p.status='confirmed' WHERE a.fee_id=f.id),0)
    AS received_cents
FROM revenue_independent_visa_fees f;

CREATE TRIGGER independent_visa_fee_correction_validate BEFORE INSERT ON revenue_independent_visa_fee_corrections
WHEN NOT EXISTS (
    SELECT 1 FROM revenue_independent_visa_fees f
    JOIN revenue_independent_visa_fee_balances b ON b.fee_id=f.id
    JOIN visa_cases v ON v.id=f.visa_case_id AND v.applicant_id=f.applicant_id AND v.visa_subclass=f.subclass
    WHERE f.id=NEW.fee_id AND v.student_id IS NULL AND v.application_cycle_id IS NULL AND v.archived_at IS NULL
      AND NEW.previous_net_cents=b.net_cents AND NEW.net_cents>=b.received_cents
)
BEGIN SELECT RAISE(ABORT,'Independent Visa fee correction authority mismatch'); END;
CREATE TRIGGER independent_visa_fee_corrections_no_update BEFORE UPDATE ON revenue_independent_visa_fee_corrections
BEGIN SELECT RAISE(ABORT,'Independent Visa fee corrections are append-only'); END;
CREATE TRIGGER independent_visa_fee_corrections_no_delete BEFORE DELETE ON revenue_independent_visa_fee_corrections
BEGIN SELECT RAISE(ABORT,'Independent Visa fee corrections are append-only'); END;

CREATE TRIGGER independent_visa_historical_allocation_validate BEFORE INSERT ON revenue_independent_visa_historical_allocations
WHEN NOT EXISTS (
    SELECT 1 FROM revenue_independent_visa_fees f
    JOIN revenue_independent_visa_fee_balances b ON b.fee_id=f.id
    JOIN visa_cases v ON v.id=f.visa_case_id AND v.applicant_id=f.applicant_id AND v.visa_subclass=f.subclass
    JOIN revenue_payments p ON p.id=NEW.payment_id
    JOIN revenue_payment_methods m ON m.id=p.payment_method_id
    JOIN revenue_documents d ON d.id=p.evidence_document_id
    WHERE f.id=NEW.fee_id AND v.student_id IS NULL AND v.application_cycle_id IS NULL AND v.archived_at IS NULL
      AND p.billing_account_id IS NULL AND p.payment_direction='received' AND p.counterparty_kind='client'
      AND p.status='confirmed' AND p.currency_code='AUD' AND p.confirmed_by=NEW.created_by
      AND m.method_code='au_personal_account' AND length(trim(p.external_reference))>0
      AND d.document_kind='client_payment_evidence' AND d.mime_type IN ('application/pdf','image/png','image/jpeg')
      AND NEW.allocated_base_cents<=b.net_cents-b.received_cents
      AND NEW.allocated_base_cents+COALESCE((SELECT SUM(a.allocated_base_cents)
          FROM revenue_independent_visa_historical_allocations a WHERE a.payment_id=p.id),0)<=p.allocated_cents
      AND NOT EXISTS (SELECT 1 FROM revenue_independent_visa_allocations a WHERE a.payment_id=p.id)
      AND NOT EXISTS (SELECT 1 FROM revenue_client_payment_allocations a WHERE a.payment_id=p.id)
)
BEGIN SELECT RAISE(ABORT,'Independent Visa historical allocation authority mismatch'); END;
CREATE TRIGGER independent_visa_historical_allocations_no_update BEFORE UPDATE ON revenue_independent_visa_historical_allocations
BEGIN SELECT RAISE(ABORT,'Independent Visa historical allocations are append-only'); END;
CREATE TRIGGER independent_visa_historical_allocations_no_delete BEFORE DELETE ON revenue_independent_visa_historical_allocations
BEGIN SELECT RAISE(ABORT,'Independent Visa historical allocations are append-only'); END;

DROP TRIGGER independent_visa_allocation_validate;
CREATE TRIGGER independent_visa_allocation_validate BEFORE INSERT ON revenue_independent_visa_allocations
WHEN NOT EXISTS (
    SELECT 1 FROM revenue_independent_visa_fees f
    JOIN revenue_independent_visa_fee_balances b ON b.fee_id=f.id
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
      AND NEW.allocated_base_cents<=b.net_cents-b.received_cents
      AND NOT EXISTS (SELECT 1 FROM revenue_independent_visa_historical_allocations h WHERE h.payment_id=p.id)
      AND NOT EXISTS (SELECT 1 FROM revenue_client_payment_allocations a WHERE a.payment_id=p.id)
)
BEGIN SELECT RAISE(ABORT,'Independent Visa payment authority mismatch'); END;

