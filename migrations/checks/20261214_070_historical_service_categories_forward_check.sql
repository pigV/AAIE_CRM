SELECT (SELECT count(*) FROM sqlite_master WHERE type='trigger'
        AND name IN ('historical_receipt_confirmed_no_update','historical_receipt_no_delete',
                     'historical_receipt_evidence_no_update','historical_receipt_evidence_no_delete'))=4
   AND EXISTS (SELECT 1 FROM pragma_table_info('revenue_historical_receipts') WHERE name='service_subject')
   AND NOT EXISTS (SELECT 1 FROM pragma_foreign_key_check('revenue_historical_receipt_evidence'))
   AND NOT EXISTS (SELECT 1 FROM pragma_foreign_key_check('revenue_historical_receipts'));
