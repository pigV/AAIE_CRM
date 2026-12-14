SELECT (SELECT count(*) FROM pragma_table_info('revenue_approved_parent_fees'))=3
 AND EXISTS(SELECT 1 FROM sqlite_master WHERE name='revenue_client_payment_allocations_validate'
 AND instr(sql,'revenue_approved_parent_fees')>0 AND instr(sql,'revenue_confirmed_guardian_fee_cases')>0);
