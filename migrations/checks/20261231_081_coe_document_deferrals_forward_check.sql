SELECT CASE WHEN
    EXISTS (SELECT 1 FROM sqlite_master WHERE type='table' AND name='coe_document_deferrals')
    AND EXISTS (SELECT 1 FROM sqlite_master WHERE type='trigger' AND name='coe_document_deferral_owner_check')
    AND NOT EXISTS (SELECT 1 FROM pragma_foreign_key_check('coe_document_deferrals'))
THEN 1 ELSE 0 END;
