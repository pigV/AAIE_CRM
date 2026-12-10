WITH expected(method_code, effective_from) AS (
    VALUES ('alipay','2025-11-04'),('cn_personal_account','2025-12-29')
)
SELECT
    EXISTS (SELECT 1 FROM revenue_payment_methods WHERE method_code='cn_personal_account' AND status='active')
    AND NOT EXISTS (
        SELECT 1 FROM expected e
        JOIN revenue_payment_methods m ON m.method_code=e.method_code AND m.status='active'
        WHERE NOT EXISTS (
            SELECT 1 FROM revenue_payment_method_rule_versions r
            WHERE r.uid='payment-method-rule-2025-' || m.method_code || '-v1'
              AND r.payment_method_id=m.id AND r.status='active'
              AND r.effective_from=e.effective_from AND r.effective_to='2025-12-31'
              AND r.gst_rate_basis_points=0 AND r.surcharge_basis_points=0
              AND NOT EXISTS (
                  SELECT 1 FROM revenue_payment_method_rule_versions other
                  WHERE other.payment_method_id=m.id AND other.status='active' AND other.id<>r.id
                    AND other.effective_from<=r.effective_to
                    AND (other.effective_to IS NULL OR other.effective_to>=r.effective_from)
              )
        )
    );
