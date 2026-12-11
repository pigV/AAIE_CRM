-- Date from the CoE document, confirmed as part of ordinary CoE intake.
ALTER TABLE coe_oshc ADD COLUMN coe_issued_date TEXT
  CHECK (
    coe_issued_date IS NULL OR (
      coe_issued_date GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'
      AND date(coe_issued_date, '+0 days') IS coe_issued_date
    )
  );
