SELECT (SELECT COUNT(*) FROM sqlite_master WHERE type='index' AND name IN
    ('idx_academic_group_version','idx_academic_group_import'))=2
AND EXISTS (SELECT 1 FROM pragma_foreign_key_list('school_ranking_import_rows')
            WHERE "from"='group_id' AND "table"='school_academic_groups')
AND EXISTS (SELECT 1 FROM pragma_foreign_key_list('school_academic_rankings')
            WHERE "from"='group_id' AND "table"='school_academic_groups')
AND NOT EXISTS (
    SELECT 1 FROM school_academic_rankings a LEFT JOIN school_academic_groups g ON a.group_id=g.id
    WHERE a.group_id IS NOT NULL AND (a.school_id IS NOT g.school_id OR a.source_name IS NOT g.source_name)
)
AND NOT EXISTS (
    SELECT 1 FROM school_ranking_import_rows r LEFT JOIN school_academic_groups g ON r.group_id=g.id
    WHERE r.group_id IS NOT NULL AND r.suggested_school_id IS NOT g.school_id
);
