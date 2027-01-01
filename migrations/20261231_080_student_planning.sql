CREATE TABLE student_planning_profiles (
    student_id TEXT PRIMARY KEY REFERENCES students(student_id),
    grade_year INTEGER,
    grade_level INTEGER,
    bachelor_end_date TEXT,
    updated_by INTEGER NOT NULL REFERENCES users(id),
    updated_at TEXT NOT NULL,
    CHECK ((grade_year IS NULL) = (grade_level IS NULL)),
    CHECK (grade_year BETWEEN 1900 AND 9998),
    CHECK (grade_level BETWEEN 0 AND 12),
    CHECK (bachelor_end_date IS NULL OR date(bachelor_end_date) IS bachelor_end_date)
);

CREATE TABLE student_planning_followups (
    student_id TEXT NOT NULL REFERENCES students(student_id),
    plan_key TEXT NOT NULL,
    target_date TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('pending','contacted','started','completed','deferred')),
    owner_id INTEGER REFERENCES users(id),
    reminder_date TEXT,
    notes TEXT NOT NULL DEFAULT '',
    revision INTEGER NOT NULL DEFAULT 1,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(student_id, plan_key)
);

CREATE TABLE student_planning_history (
    id INTEGER PRIMARY KEY,
    student_id TEXT NOT NULL REFERENCES students(student_id),
    plan_key TEXT NOT NULL,
    event_json TEXT NOT NULL CHECK(json_valid(event_json)),
    actor_id INTEGER REFERENCES users(id),
    occurred_at TEXT NOT NULL
);

CREATE INDEX student_planning_history_by_student
    ON student_planning_history(student_id, id DESC);
