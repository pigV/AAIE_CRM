-- Add the verified historical period without changing the 2026 rule versions.
-- An uninitialized authority may not have seeded Alipay yet. Its bootstrap
-- adds the matching historical rule if the domestic-account rule is active.
INSERT INTO revenue_payment_method_rule_versions(
    uid, payment_method_id, effective_from, effective_to, gst_rate_basis_points,
    surcharge_basis_points, status, created_at
)
SELECT 'payment-method-rule-2025-' || m.method_code || '-v1', m.id,
       dates.effective_from, '2025-12-31', 0, 0, 'active',
       strftime('%Y-%m-%dT%H:%M:%SZ', 'now')
FROM revenue_payment_methods m
JOIN (
    SELECT 'alipay' AS method_code, '2025-11-04' AS effective_from
    UNION ALL
    SELECT 'cn_personal_account', '2025-12-29'
) dates ON dates.method_code=m.method_code
WHERE m.status='active'
ON CONFLICT(uid) DO UPDATE SET status='active';
