-- Retain the rule and receipt authority for issued receipts. Disable new collections.
UPDATE revenue_payment_methods SET status='inactive' WHERE method_code='cn_personal_account';
