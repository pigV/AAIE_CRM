-- Once business rows exist, retain the financial history and use a forward correction.
CREATE TEMP TABLE independent_visa_rollback_guard (empty INTEGER NOT NULL CHECK(empty=1));
INSERT INTO independent_visa_rollback_guard
SELECT NOT EXISTS (SELECT 1 FROM revenue_independent_visa_fees)
   AND NOT EXISTS (SELECT 1 FROM revenue_independent_visa_allocations);
DROP TABLE revenue_independent_visa_allocations;
DROP TABLE revenue_independent_visa_fees;
DROP TABLE independent_visa_rollback_guard;
