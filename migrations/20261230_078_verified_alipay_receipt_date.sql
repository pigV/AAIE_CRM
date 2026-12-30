-- Confirmed historical Alipay receipts dated 2025-08-19 only.
INSERT INTO revenue_payment_method_rule_versions(
    uid,payment_method_id,effective_from,effective_to,gst_rate_basis_points,
    surcharge_basis_points,status,created_at
)
SELECT 'payment-method-rule-2025-08-19-alipay-v1',m.id,'2025-08-19','2025-08-19',
       0,0,'active',strftime('%Y-%m-%dT%H:%M:%SZ','now')
  FROM revenue_payment_methods m
 WHERE m.method_code='alipay'
ON CONFLICT(uid) DO UPDATE SET status='active';
