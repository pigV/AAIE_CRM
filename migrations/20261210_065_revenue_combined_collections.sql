-- Link two independently allocated payment fragments to their one original transfer.
-- Existing payments, allocations, evidence and ledger entries remain unchanged.
CREATE TABLE revenue_combined_collections (
    id INTEGER PRIMARY KEY,
    uid TEXT NOT NULL UNIQUE,
    source_payment_id INTEGER NOT NULL UNIQUE
        REFERENCES revenue_payments(id) ON DELETE RESTRICT,
    supplementary_payment_id INTEGER NOT NULL UNIQUE
        REFERENCES revenue_payments(id) ON DELETE RESTRICT,
    gross_original_cents INTEGER NOT NULL CHECK(typeof(gross_original_cents)='integer' AND gross_original_cents>0),
    transaction_reference TEXT COLLATE NOCASE UNIQUE
        CHECK(transaction_reference=trim(transaction_reference) AND length(transaction_reference)>0),
    confirmed_by INTEGER NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
    created_at TEXT NOT NULL,
    CHECK(source_payment_id<>supplementary_payment_id)
);

CREATE TRIGGER revenue_combined_collections_validate
BEFORE INSERT ON revenue_combined_collections
WHEN NOT EXISTS (
    SELECT 1 FROM revenue_payments prior
    JOIN revenue_payments extra ON extra.id=NEW.supplementary_payment_id
    JOIN revenue_client_payment_allocations a ON a.payment_id=prior.id
    JOIN revenue_client_payment_allocations b ON b.payment_id=extra.id
    JOIN revenue_fee_items original_fee ON original_fee.id=a.fee_item_id
    JOIN revenue_fee_items guardian_fee ON guardian_fee.id=b.fee_item_id
    JOIN revenue_commercial_cases c ON c.id=original_fee.commercial_case_id
    JOIN revenue_fee_item_visa_links visa_authority ON visa_authority.fee_item_id=guardian_fee.id
         AND visa_authority.commercial_case_id=c.id
    JOIN revenue_documents d ON d.id=prior.evidence_document_id
    JOIN revenue_payment_methods m ON m.id=prior.payment_method_id
    WHERE prior.id=NEW.source_payment_id
      AND prior.status='confirmed' AND extra.status='confirmed'
      AND prior.payment_direction='received' AND extra.payment_direction='received'
      AND prior.counterparty_kind='client' AND extra.counterparty_kind='client'
      AND prior.currency_code='CNY' AND extra.currency_code='CNY'
      AND prior.received_date=extra.received_date AND extra.confirmed_by=NEW.confirmed_by
      AND extra.external_reference IS NEW.transaction_reference COLLATE BINARY
      AND (COALESCE(trim(prior.external_reference),'')='' OR
           trim(prior.external_reference)=NEW.transaction_reference COLLATE NOCASE)
      AND d.id=extra.evidence_document_id AND d.document_kind='client_payment_evidence'
      AND d.mime_type IN ('application/pdf','image/png','image/jpeg') AND d.size_bytes>0
      AND m.id=extra.payment_method_id AND m.method_code IN ('alipay','wechat','cn_personal_account')
      AND a.method_code_snapshot=m.method_code AND b.method_code_snapshot=m.method_code
      AND a.gst_cents=0 AND b.gst_cents=0
      AND original_fee.id<>guardian_fee.id AND guardian_fee.milestone_code='guardian-590'
      AND guardian_fee.commercial_case_id=c.id
      AND original_fee.student_id=c.student_id AND guardian_fee.student_id=c.student_id
      AND original_fee.billing_account_id=prior.billing_account_id
      AND guardian_fee.billing_account_id=extra.billing_account_id
      AND prior.billing_account_id=extra.billing_account_id
      AND prior.amount_cents+extra.amount_cents=NEW.gross_original_cents
      AND NOT EXISTS (
          SELECT 1 FROM revenue_combined_collections link
          WHERE link.source_payment_id IN (prior.id, extra.id)
             OR link.supplementary_payment_id IN (prior.id, extra.id)
      )
      AND NOT EXISTS (
          SELECT 1 FROM revenue_refunds r
          WHERE r.payment_uid IN (prior.uid,extra.uid) AND r.status IN ('requested','approved','paid')
      )
      AND NOT EXISTS (
          SELECT 1 FROM revenue_ledger_entries e
          WHERE e.source_uid IN (prior.uid,extra.uid) AND e.event_type IN ('refund','reversal')
      )
      AND NOT EXISTS (
          SELECT 1 FROM revenue_payments other
          LEFT JOIN revenue_documents other_proof ON other_proof.id=other.evidence_document_id
          WHERE other.id NOT IN (prior.id,extra.id)
            AND other.counterparty_kind='client' AND other.payment_direction='received'
            AND (other_proof.sha256=d.sha256 OR
                 trim(other.external_reference)=NEW.transaction_reference COLLATE NOCASE)
      )
)
BEGIN
    SELECT RAISE(ABORT,'Revenue combined collection payment authority mismatch');
END;

CREATE TRIGGER revenue_combined_collections_no_update
BEFORE UPDATE ON revenue_combined_collections
BEGIN
    SELECT RAISE(ABORT,'Revenue combined collections are append-only');
END;

CREATE TRIGGER revenue_combined_collections_no_delete
BEFORE DELETE ON revenue_combined_collections
BEGIN
    SELECT RAISE(ABORT,'Revenue combined collections are append-only');
END;
