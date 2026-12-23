SELECT EXISTS (
    SELECT 1 FROM sqlite_master
    WHERE type='table' AND name='parent_form_student_categories'
) AND NOT EXISTS (
    SELECT 1 FROM parent_form_student_categories category
    JOIN parent_form_tokens link USING(token)
    WHERE category.reported_category IS NOT NULL AND link.submitted_at IS NULL
);
