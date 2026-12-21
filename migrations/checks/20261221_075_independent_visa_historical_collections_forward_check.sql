SELECT (SELECT COUNT(*)=2 FROM sqlite_master WHERE type='table' AND name IN (
    'revenue_independent_visa_fee_corrections','revenue_independent_visa_historical_allocations'
))
AND NOT EXISTS (SELECT 1 FROM revenue_independent_visa_fee_balances WHERE received_cents>net_cents)
AND (SELECT COUNT(*)=7 FROM sqlite_master WHERE type='trigger' AND name IN (
    'independent_visa_allocation_validate','independent_visa_fee_correction_validate',
    'independent_visa_fee_corrections_no_update','independent_visa_fee_corrections_no_delete',
    'independent_visa_historical_allocation_validate','independent_visa_historical_allocations_no_update',
    'independent_visa_historical_allocations_no_delete'
));
