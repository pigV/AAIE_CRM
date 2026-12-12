SELECT EXISTS (
    SELECT 1 FROM sqlite_master
    WHERE type='trigger' AND tbl_name='revenue_client_payment_allocations'
      AND name='revenue_client_payment_allocations_no_overallocation'
      AND instr(sql, 'JOIN revenue_payments p ON p.id=a.payment_id AND p.status=''confirmed''')>0
      AND instr(sql, 'a.fee_item_id=NEW.fee_item_id')>0
      AND instr(sql, '+ NEW.allocated_base_cents')>0
      AND instr(sql, 'SELECT f.net_cents FROM revenue_fee_items f WHERE f.id=NEW.fee_item_id')>0
) AND (
    SELECT COUNT(*) FROM sqlite_master
    WHERE type='trigger' AND tbl_name='revenue_client_payment_allocations'
      AND name IN ('revenue_client_payment_allocations_validate',
                   'revenue_client_payment_allocations_no_update',
                   'revenue_client_payment_allocations_no_delete')
)=3;
