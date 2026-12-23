-- Preserve the staff selection, parent evidence and review decision separately.
CREATE TABLE parent_form_student_categories (
    token TEXT PRIMARY KEY REFERENCES parent_form_tokens(token) ON DELETE CASCADE,
    selected_category TEXT NOT NULL CHECK(selected_category IN ('local','international')),
    reported_visa_status TEXT,
    reported_category TEXT CHECK(reported_category IN ('local','international','unknown')),
    confirmed_category TEXT CHECK(confirmed_category IN ('local','international')),
    confirmed_by INTEGER REFERENCES users(id),
    confirmed_at TEXT,
    CHECK ((reported_category IS NULL) = (reported_visa_status IS NULL)),
    CHECK ((confirmed_category IS NULL) = (confirmed_by IS NULL)),
    CHECK ((confirmed_category IS NULL) = (confirmed_at IS NULL)),
    CHECK (confirmed_category IS NULL OR
           (reported_category IS NOT NULL AND reported_category <> selected_category))
);
