-- Education authority approval date, distinct from issue, effect and review.
-- Existing records retain NULL until the actual date is verified.
ALTER TABLE transfer_confirmation_reviews ADD COLUMN approval_date TEXT
  CHECK (
    approval_date IS NULL OR (
      approval_date GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'
      AND date(approval_date, '+0 days') IS approval_date
    )
  );
