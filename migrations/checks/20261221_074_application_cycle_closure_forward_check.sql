SELECT count(*) = 3
FROM sqlite_master
WHERE type='table' AND name IN (
    'application_cycle_closures','application_cycle_visa_scope_reviews','transfer_confirmation_reviews'
);
