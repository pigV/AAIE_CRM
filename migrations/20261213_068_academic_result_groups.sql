-- No change to the school master or to ungrouped academic results.
CREATE TABLE school_academic_groups (
    id INTEGER PRIMARY KEY,
    school_id INTEGER NOT NULL REFERENCES schools(id),
    source_name TEXT NOT NULL,
    group_code TEXT NOT NULL,
    official_name TEXT NOT NULL,
    display_name TEXT NOT NULL,
    group_type TEXT NOT NULL,
    locality TEXT NOT NULL,
    display_order INTEGER NOT NULL,
    UNIQUE(school_id, source_name, group_code),
    UNIQUE(source_name, official_name, locality)
);
ALTER TABLE school_ranking_import_rows ADD COLUMN group_id INTEGER REFERENCES school_academic_groups(id);
ALTER TABLE school_academic_rankings ADD COLUMN group_id INTEGER REFERENCES school_academic_groups(id);
CREATE UNIQUE INDEX idx_academic_group_version
ON school_academic_rankings(school_id, data_year, source_name, group_id, COALESCE(version_key,''))
WHERE group_id IS NOT NULL;
CREATE UNIQUE INDEX idx_academic_group_import
ON school_ranking_import_rows(import_id, group_id) WHERE group_id IS NOT NULL;
