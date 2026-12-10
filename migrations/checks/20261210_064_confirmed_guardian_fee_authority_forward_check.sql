SELECT (SELECT COUNT(*) FROM sqlite_master
         WHERE type='trigger'
           AND name IN ('revenue_fee_item_visa_links_validate',
                        'revenue_client_payment_allocations_validate',
                        'revenue_visa_receipt_snapshots_validate')
           AND instr(sql,'revenue_confirmed_guardian_fee_cases')>0)=3
   AND EXISTS (SELECT 1 FROM sqlite_master
                WHERE type='view' AND name='revenue_confirmed_guardian_fee_cases')
   AND (SELECT COUNT(*) FROM pragma_table_info('revenue_confirmed_guardian_fee_cases'))=3
   AND EXISTS (SELECT 1 FROM sqlite_master
                WHERE type='index' AND name='idx_revenue_audit_guardian_fee_bound');
