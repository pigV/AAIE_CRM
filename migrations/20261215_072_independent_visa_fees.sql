CREATE TABLE revenue_independent_visa_fees (
    id INTEGER PRIMARY KEY,
    uid TEXT NOT NULL UNIQUE,
    visa_case_id INTEGER NOT NULL UNIQUE REFERENCES visa_cases(id) ON DELETE RESTRICT,
    applicant_id INTEGER NOT NULL REFERENCES visa_applicants(id) ON DELETE RESTRICT,
    billing_account_id INTEGER NOT NULL UNIQUE REFERENCES revenue_billing_accounts(id) ON DELETE RESTRICT,
    subclass TEXT NOT NULL CHECK(subclass IN ('500','590','600')),
    net_cents INTEGER NOT NULL CHECK(net_cents>0),
    rule_json TEXT NOT NULL CHECK(json_valid(rule_json)),
    created_by INTEGER NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
    created_at TEXT NOT NULL
);

CREATE TRIGGER independent_visa_fee_validate BEFORE INSERT ON revenue_independent_visa_fees
WHEN NOT EXISTS (
    SELECT 1 FROM visa_cases v
    WHERE v.id=NEW.visa_case_id AND v.applicant_id=NEW.applicant_id AND v.visa_subclass=NEW.subclass
      AND v.student_id IS NULL AND v.application_cycle_id IS NULL AND v.archived_at IS NULL
      AND NEW.net_cents=json_extract(NEW.rule_json,'$.net_cents')
      AND EXISTS (SELECT 1 FROM revenue_fee_rule_versions r
                  WHERE r.uid=json_extract(NEW.rule_json,'$.rule_uid'))
)
BEGIN SELECT RAISE(ABORT,'Independent Visa fee authority mismatch'); END;

CREATE TRIGGER independent_visa_fee_no_update BEFORE UPDATE ON revenue_independent_visa_fees
BEGIN SELECT RAISE(ABORT,'Independent Visa fee is immutable'); END;
CREATE TRIGGER independent_visa_fee_no_delete BEFORE DELETE ON revenue_independent_visa_fees
BEGIN SELECT RAISE(ABORT,'Independent Visa fee is immutable'); END;

CREATE TABLE revenue_independent_visa_allocations (
    payment_id INTEGER PRIMARY KEY REFERENCES revenue_payments(id) ON DELETE RESTRICT,
    fee_id INTEGER NOT NULL REFERENCES revenue_independent_visa_fees(id) ON DELETE RESTRICT,
    allocated_base_cents INTEGER NOT NULL CHECK(allocated_base_cents>0),
    gst_cents INTEGER NOT NULL CHECK(gst_cents>=0),
    payment_method_rule_version_id INTEGER NOT NULL REFERENCES revenue_payment_method_rule_versions(id) ON DELETE RESTRICT,
    created_by INTEGER NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
    created_at TEXT NOT NULL
);
CREATE INDEX independent_visa_allocation_fee_idx ON revenue_independent_visa_allocations(fee_id);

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

CREATE TRIGGER independent_visa_allocation_no_update BEFORE UPDATE ON revenue_independent_visa_allocations
BEGIN SELECT RAISE(ABORT,'Independent Visa allocation is immutable'); END;
CREATE TRIGGER independent_visa_allocation_no_delete BEFORE DELETE ON revenue_independent_visa_allocations
BEGIN SELECT RAISE(ABORT,'Independent Visa allocation is immutable'); END;
