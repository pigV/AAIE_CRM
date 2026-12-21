CREATE TABLE application_cycle_closures (
    application_cycle_id INTEGER PRIMARY KEY REFERENCES application_cycles(id) ON DELETE RESTRICT,
    result TEXT NOT NULL CHECK (result IN (
        'visa_granted','admission_completed','transfer_completed','progression_completed',
        'visa_refused','family_abandoned','other_failure'
    )),
    source TEXT NOT NULL CHECK (source IN ('staff','visa','local_admission')),
    note TEXT NOT NULL DEFAULT '',
    actor_user_id INTEGER REFERENCES users(id) ON DELETE RESTRICT,
    closed_at TEXT NOT NULL,
    CHECK (source <> 'staff' OR actor_user_id IS NOT NULL),
    CHECK (result <> 'other_failure' OR length(trim(note)) > 0)
);

CREATE TABLE application_cycle_visa_scope_reviews (
    id INTEGER PRIMARY KEY,
    application_cycle_id INTEGER NOT NULL REFERENCES application_cycles(id) ON DELETE RESTRICT,
    visa_case_ids_json TEXT NOT NULL CHECK (json_valid(visa_case_ids_json) AND json_type(visa_case_ids_json)='array'),
    reviewed_case_ids_json TEXT NOT NULL CHECK (json_valid(reviewed_case_ids_json) AND json_type(reviewed_case_ids_json)='array'),
    confirmed_by INTEGER NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
    confirmed_at TEXT NOT NULL
);
CREATE INDEX application_cycle_visa_scope_latest ON application_cycle_visa_scope_reviews(application_cycle_id,id DESC);

CREATE TABLE transfer_confirmation_reviews (
    id INTEGER PRIMARY KEY,
    application_cycle_id INTEGER NOT NULL REFERENCES application_cycles(id) ON DELETE RESTRICT,
    student_document_id INTEGER NOT NULL REFERENCES student_documents(id) ON DELETE RESTRICT,
    former_school_id INTEGER NOT NULL REFERENCES schools(id) ON DELETE RESTRICT,
    destination_school_id INTEGER NOT NULL REFERENCES schools(id) ON DELETE RESTRICT,
    issued_date TEXT NOT NULL,
    effective_date TEXT NOT NULL,
    reviewed_by INTEGER NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
    reviewed_at TEXT NOT NULL,
    UNIQUE(application_cycle_id,student_document_id),
    CHECK(former_school_id<>destination_school_id),
    CHECK(issued_date<=effective_date)
);
