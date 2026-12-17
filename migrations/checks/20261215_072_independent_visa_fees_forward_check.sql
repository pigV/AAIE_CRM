SELECT
    (SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name IN (
        'revenue_independent_visa_fees','revenue_independent_visa_allocations'
    ))=2
    AND (SELECT COUNT(*) FROM sqlite_master WHERE type='trigger' AND tbl_name IN (
        'revenue_independent_visa_fees','revenue_independent_visa_allocations'
    ))=6;
