SELECT
    (SELECT COUNT(*) FROM pragma_table_info('revenue_combined_collections')
      WHERE name IN ('id','uid','source_payment_id','supplementary_payment_id',
                    'gross_original_cents','transaction_reference','confirmed_by','created_at'))=8
    AND (SELECT COUNT(*) FROM pragma_foreign_key_list('revenue_combined_collections'))=3
    AND (SELECT COUNT(*) FROM pragma_index_list('revenue_combined_collections') WHERE "unique"=1)=4
    AND (SELECT COUNT(*) FROM sqlite_master WHERE type='trigger'
         AND tbl_name='revenue_combined_collections'
         AND name IN ('revenue_combined_collections_validate',
                      'revenue_combined_collections_no_update',
                      'revenue_combined_collections_no_delete'))=3;
