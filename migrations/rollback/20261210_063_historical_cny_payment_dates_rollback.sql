-- Keep rule IDs referenced by any approved historical payments.
UPDATE revenue_payment_method_rule_versions SET status='retired'
WHERE uid IN ('payment-method-rule-2025-alipay-v1','payment-method-rule-2025-cn_personal_account-v1');
