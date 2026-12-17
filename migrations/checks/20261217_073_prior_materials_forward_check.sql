SELECT count(*)=2 FROM sqlite_master WHERE type='table' AND name IN ('parent_form_tokens','parent_form_intake_type_change_events') AND sql LIKE '%new_student_progression%';
SELECT count(*)=7 FROM sqlite_master WHERE type='trigger' AND tbl_name IN ('parent_form_tokens','parent_form_intake_type_change_events');
SELECT count(*)=3 FROM sqlite_master WHERE type='trigger' AND tbl_name='prior_materials';
SELECT NOT EXISTS(SELECT 1 FROM prior_materials p LEFT JOIN application_cycles c ON c.id=p.first_cycle_id WHERE c.id IS NULL OR c.student_id<>p.student_id);
