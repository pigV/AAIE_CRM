-- Reversed payments keep their allocations for audit but no longer settle a fee.
DROP TRIGGER revenue_client_payment_allocations_no_overallocation;

CREATE TRIGGER revenue_client_payment_allocations_no_overallocation
BEFORE INSERT ON revenue_client_payment_allocations
WHEN (
  COALESCE((
    SELECT SUM(a.allocated_base_cents)
      FROM revenue_client_payment_allocations a
      JOIN revenue_payments p ON p.id=a.payment_id AND p.status='confirmed'
     WHERE a.fee_item_id=NEW.fee_item_id
  ),0) + NEW.allocated_base_cents
) > COALESCE((
  SELECT f.net_cents FROM revenue_fee_items f WHERE f.id=NEW.fee_item_id
),-1)
BEGIN
  SELECT RAISE(ABORT,'Revenue client allocation exceeds fee item final base');
END;
