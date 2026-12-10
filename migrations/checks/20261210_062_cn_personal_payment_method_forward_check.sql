SELECT
    EXISTS (SELECT 1 FROM sqlite_master WHERE type='trigger'
             AND name='revenue_visa_receipt_snapshots_validate' AND sql LIKE '%cn_personal_account%')
    AND EXISTS (SELECT 1 FROM revenue_payment_methods m
                      JOIN revenue_payment_method_rule_versions r ON r.payment_method_id=m.id
                     WHERE m.method_code='cn_personal_account' AND m.status='active'
                       AND r.status='active' AND r.gst_rate_basis_points=0);
