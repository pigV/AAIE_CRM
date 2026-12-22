SELECT EXISTS (
    SELECT 1 FROM pragma_table_info('transfer_confirmation_reviews')
    WHERE name='approval_date' AND type='TEXT' AND "notnull"=0
) AND NOT EXISTS (
    SELECT 1 FROM transfer_confirmation_reviews
    WHERE approval_date IS NOT NULL
      AND date(approval_date, '+0 days') IS NOT approval_date
);
