SELECT EXISTS (
    SELECT 1 FROM pragma_table_info('coe_oshc')
    WHERE name='coe_issued_date' AND type='TEXT' AND "notnull"=0
) AND NOT EXISTS (
    SELECT 1 FROM coe_oshc
    WHERE coe_issued_date IS NOT NULL
      AND date(coe_issued_date, '+0 days') IS NOT coe_issued_date
);
