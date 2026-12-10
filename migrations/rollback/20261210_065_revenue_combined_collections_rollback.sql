-- Only remove an unused schema. Keep financial groupings if any were posted.
CREATE TEMP TABLE IF NOT EXISTS revenue_combined_collections_rollback_guard (
    existing_group INTEGER CHECK(existing_group=0)
);
INSERT INTO revenue_combined_collections_rollback_guard
SELECT EXISTS(SELECT 1 FROM revenue_combined_collections);
DROP TABLE temp.revenue_combined_collections_rollback_guard;
DROP TABLE revenue_combined_collections;
