CREATE TABLE coe_document_deferrals (
    previous_id INTEGER NOT NULL REFERENCES coe_oshc(id) ON DELETE RESTRICT,
    replacement_id INTEGER NOT NULL REFERENCES coe_oshc(id) ON DELETE RESTRICT,
    document_role TEXT NOT NULL CHECK (document_role IN ('COE', 'CAAW')),
    confirmed_by INTEGER NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
    confirmed_at TEXT NOT NULL,
    PRIMARY KEY (previous_id, document_role),
    UNIQUE (replacement_id, document_role),
    CHECK (replacement_id > previous_id)
);

CREATE TRIGGER coe_document_deferral_owner_check
BEFORE INSERT ON coe_document_deferrals
WHEN NOT EXISTS (
    SELECT 1
      FROM coe_oshc previous
      JOIN coe_oshc replacement ON replacement.id=NEW.replacement_id
     WHERE previous.id=NEW.previous_id AND previous.student_id=replacement.student_id
       AND previous.application_cycle_id IS NOT NULL
       AND previous.application_cycle_id=replacement.application_cycle_id
       AND previous.document_kind IN (NEW.document_role, 'COE_CAAW')
       AND replacement.document_kind IN (NEW.document_role, 'COE_CAAW')
)
BEGIN SELECT RAISE(ABORT, 'Deferral must preserve student, cycle and document role'); END;
