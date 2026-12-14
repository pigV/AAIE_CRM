-- Preserve the preceding academic group contract.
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

SELECT
  (SELECT group_concat(name, ',') FROM pragma_table_info('atar_checks'))
    = 'school_id,year,checked,pages,status,issues'
  AND (SELECT group_concat(name, ',') FROM pragma_table_info('atar_evidence'))
    = 'id,school_id,year,scope,metric,value,source_url,digest,published,fetched,excerpt,flag,evidence_key,status,actor,reviewed'
  AND (SELECT group_concat(name, ',') FROM pragma_table_info('atar_review_history'))
    = 'id,evidence_id,action,actor,stamp,reason'
  AND (SELECT group_concat(name, ',') FROM pragma_table_info('atar_checks') WHERE pk>0)
    = 'school_id,year'
  AND EXISTS (SELECT 1 FROM pragma_foreign_key_list('atar_checks')
              WHERE "from"='school_id' AND "table"='schools' AND "to"='id')
  AND EXISTS (SELECT 1 FROM pragma_foreign_key_list('atar_evidence')
              WHERE "from"='school_id' AND "table"='schools' AND "to"='id')
  AND EXISTS (SELECT 1 FROM pragma_foreign_key_list('atar_review_history')
              WHERE "from"='evidence_id' AND "table"='atar_evidence' AND "to"='id')
  AND EXISTS (SELECT 1 FROM pragma_index_list('atar_evidence') i
              WHERE i."unique"=1 AND i.partial=0 AND
              (SELECT group_concat(name, ',') FROM pragma_index_info(i.name))='evidence_key')
  AND EXISTS (SELECT 1 FROM pragma_index_list('atar_evidence')
              WHERE name='atar_one_confirmed' AND "unique"=1 AND partial=1)
  AND (SELECT group_concat(name, ',') FROM pragma_index_info('atar_one_confirmed'))
    = 'school_id,year,scope,metric'
  AND (SELECT sql FROM sqlite_master WHERE name='atar_one_confirmed')
    LIKE '%WHERE status=''Confirmed'''
  AND (SELECT group_concat(name, ',') FROM pragma_index_info('atar_by_school'))
    = 'school_id,year,status'
  AND NOT EXISTS (SELECT 1 FROM pragma_foreign_key_check('atar_checks'))
  AND NOT EXISTS (SELECT 1 FROM pragma_foreign_key_check('atar_evidence'))
  AND NOT EXISTS (SELECT 1 FROM pragma_foreign_key_check('atar_review_history'));
