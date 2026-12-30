SELECT NOT EXISTS (
    SELECT 1 FROM revenue_payment_methods m WHERE m.method_code='alipay'
) OR (
    SELECT COUNT(*)=1 AND COALESCE(SUM(r.uid='payment-method-rule-2025-08-19-alipay-v1'
        AND r.effective_from='2025-08-19' AND r.effective_to='2025-08-19'
        AND r.gst_rate_basis_points=0 AND r.surcharge_basis_points=0),0)=1
      FROM revenue_payment_method_rule_versions r
      JOIN revenue_payment_methods m ON m.id=r.payment_method_id
     WHERE m.method_code='alipay' AND r.status='active' AND r.effective_from<='2025-08-19'
       AND (r.effective_to IS NULL OR r.effective_to>='2025-08-19')
);
