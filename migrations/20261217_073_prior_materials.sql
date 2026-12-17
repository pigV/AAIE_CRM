-- migration_mode: sqlite_fk_off_rebuild

-- Copy both tables before replacing their CHECK constraints. Preserve all IDs and guards.

CREATE TABLE saved_073_parent_form_tokens AS SELECT * FROM parent_form_tokens;

CREATE TABLE saved_073_parent_form_intake_type_change_events AS SELECT * FROM parent_form_intake_type_change_events;

DROP TABLE parent_form_intake_type_change_events;

DROP TABLE parent_form_tokens;

CREATE TABLE parent_form_tokens (
  token TEXT PRIMARY KEY, consultant_id INTEGER REFERENCES users(id), student_hint TEXT,
  expires_at TEXT NOT NULL, submitted_at TEXT, invalidated_at TEXT, student_id TEXT,
  created_by INTEGER NOT NULL REFERENCES users(id), created_at TEXT NOT NULL
, intake_type TEXT
  CHECK(intake_type IS NULL OR intake_type IN (
    'ordinary_new_application','new_student_transfer','new_student_progression'
  )));

INSERT INTO parent_form_tokens
SELECT token,consultant_id,student_hint,expires_at,submitted_at,invalidated_at,student_id,created_by,created_at,intake_type
FROM saved_073_parent_form_tokens;

DROP TABLE saved_073_parent_form_tokens;

CREATE TABLE parent_form_intake_type_change_events (
  id INTEGER PRIMARY KEY,
  parent_form_token TEXT NOT NULL
    REFERENCES parent_form_tokens(token) ON DELETE RESTRICT,
  previous_intake_type TEXT NOT NULL CHECK(previous_intake_type IN (
    'ordinary_new_application','new_student_transfer','new_student_progression'
  )),
  new_intake_type TEXT NOT NULL CHECK(new_intake_type IN (
    'ordinary_new_application','new_student_transfer','new_student_progression'
  )),
  changed_by INTEGER NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
  changed_at TEXT NOT NULL CHECK(length(trim(changed_at))>0),
  CHECK(previous_intake_type<>new_intake_type)
);

INSERT INTO parent_form_intake_type_change_events SELECT * FROM saved_073_parent_form_intake_type_change_events;

DROP TABLE saved_073_parent_form_intake_type_change_events;

CREATE INDEX idx_parent_form_tokens_student_created ON parent_form_tokens(student_id, created_at DESC);

CREATE INDEX idx_parent_form_tokens_created ON parent_form_tokens(created_at DESC);

CREATE INDEX idx_parent_form_intake_change_token
ON parent_form_intake_type_change_events(parent_form_token,changed_at,id);

CREATE TRIGGER parent_form_tokens_intake_required_insert_035
BEFORE INSERT ON parent_form_tokens
WHEN NEW.intake_type IS NULL
BEGIN
  SELECT RAISE(ABORT,'Parent Link intake type is required');
END;

CREATE TRIGGER parent_form_intake_change_validate_035
BEFORE INSERT ON parent_form_intake_type_change_events
WHEN NOT EXISTS (
  SELECT 1 FROM parent_form_tokens AS token
   WHERE token.token=NEW.parent_form_token
     AND token.intake_type=NEW.previous_intake_type
     AND token.intake_type IS NOT NULL
)
OR EXISTS (
  SELECT 1 FROM application_cycles AS cycle
   WHERE cycle.parent_form_token=NEW.parent_form_token
     AND (
       cycle.cycle_type<>'initial'
       OR cycle.status<>'active'
       OR cycle.source_student_case_id IS NOT NULL
     )
)
OR EXISTS (
  SELECT 1
    FROM application_cycles AS cycle
    JOIN contracts AS contract ON contract.application_cycle_id=cycle.id
   WHERE cycle.parent_form_token=NEW.parent_form_token
     AND contract.contract_type='LocalStudentApplicationContract'
     AND contract.contract_status='FullyExecuted'
     AND contract.deleted_at IS NULL
     AND contract.voided_at IS NULL
)
OR EXISTS (
  SELECT 1
    FROM application_cycles AS cycle
    JOIN private_school_applications AS application
      ON application.application_cycle_id=cycle.id
   WHERE cycle.parent_form_token=NEW.parent_form_token
     AND application.status<>'not_submitted'
)
OR EXISTS (
  SELECT 1
    FROM application_cycles AS cycle
    JOIN public_application_groups AS application
      ON application.application_cycle_id=cycle.id
   WHERE cycle.parent_form_token=NEW.parent_form_token
     AND application.status<>'draft'
)
OR EXISTS (
  SELECT 1
    FROM application_cycles AS cycle
    JOIN offer_received_events AS offer ON offer.application_cycle_id=cycle.id
   WHERE cycle.parent_form_token=NEW.parent_form_token
)
OR EXISTS (
  SELECT 1
    FROM application_cycles AS cycle
    JOIN cycle_final_acceptances AS acceptance
      ON acceptance.application_cycle_id=cycle.id
   WHERE cycle.parent_form_token=NEW.parent_form_token
)
OR EXISTS (
  SELECT 1
    FROM application_cycles AS cycle
    JOIN coe_oshc AS coe ON coe.application_cycle_id=cycle.id
   WHERE cycle.parent_form_token=NEW.parent_form_token
)
OR EXISTS (
  SELECT 1
    FROM parent_form_tokens AS token
    JOIN application_cycles AS transfer_cycle
      ON transfer_cycle.student_id=token.student_id
   WHERE token.token=NEW.parent_form_token
     AND transfer_cycle.cycle_type='transfer'
     AND transfer_cycle.status='active'
)
BEGIN
  SELECT RAISE(ABORT,'Parent Link intake correction gate rejected');
END;

CREATE TRIGGER parent_form_intake_change_apply_035
AFTER INSERT ON parent_form_intake_type_change_events
BEGIN
  UPDATE parent_form_tokens
     SET intake_type=NEW.new_intake_type
   WHERE token=NEW.parent_form_token
     AND intake_type=NEW.previous_intake_type;
END;

CREATE TRIGGER parent_form_tokens_intake_update_guard_035
BEFORE UPDATE OF intake_type ON parent_form_tokens
WHEN NEW.intake_type IS NOT OLD.intake_type
 AND NOT EXISTS (
   SELECT 1
     FROM parent_form_intake_type_change_events AS event
    WHERE event.id=(
      SELECT max(latest.id)
        FROM parent_form_intake_type_change_events AS latest
       WHERE latest.parent_form_token=OLD.token
    )
      AND event.parent_form_token=OLD.token
      AND event.previous_intake_type=OLD.intake_type
      AND event.new_intake_type=NEW.intake_type
 )
BEGIN
  SELECT RAISE(ABORT,'Parent Link intake type requires a correction event');
END;

CREATE TRIGGER parent_form_intake_change_no_update_035
BEFORE UPDATE ON parent_form_intake_type_change_events BEGIN
  SELECT RAISE(ABORT,'Parent Link intake correction events are append-only');
END;

CREATE TRIGGER parent_form_intake_change_no_delete_035
BEFORE DELETE ON parent_form_intake_type_change_events BEGIN
  SELECT RAISE(ABORT,'Parent Link intake correction events are append-only');
END;

CREATE TRIGGER transfer_source_parent_intake_guard_041
BEFORE UPDATE OF student_id,intake_type ON parent_form_tokens
WHEN (NEW.student_id IS NOT OLD.student_id OR NEW.intake_type IS NOT OLD.intake_type)
 AND EXISTS(SELECT 1 FROM transfer_source_authorities WHERE parent_form_token=OLD.token AND lifecycle_state IN ('verified','consumed'))
BEGIN SELECT RAISE(ABORT,'Consumed Transfer Parent intake evidence is immutable'); END;

-- Anchor every file to the original engagement, including after case takeover.
CREATE TABLE prior_materials (
 id INTEGER PRIMARY KEY,
 student_id TEXT NOT NULL REFERENCES students(student_id),
 first_cycle_id INTEGER NOT NULL REFERENCES application_cycles(id),
 intake TEXT NOT NULL CHECK(intake IN ('transfer','progression')),
 module TEXT NOT NULL CHECK(module IN ('offer','coe','visa')),
 original_name TEXT NOT NULL,
 stored_name TEXT NOT NULL UNIQUE,
 kind TEXT NOT NULL,
 extracted_json TEXT NOT NULL CHECK(json_valid(extracted_json)),
 reviewed_json TEXT CHECK(json_valid(reviewed_json)),
 uploaded_by INTEGER NOT NULL REFERENCES users(id),
 uploaded_at TEXT NOT NULL,
 reviewed_by INTEGER REFERENCES users(id),
 reviewed_at TEXT,
 voided_by INTEGER REFERENCES users(id),
 voided_at TEXT,
 void_reason TEXT,
 CHECK((reviewed_at IS NULL)=(reviewed_by IS NULL)),
 CHECK((voided_at IS NULL)=(voided_by IS NULL))
);
CREATE INDEX prior_material_owner ON prior_materials(student_id,first_cycle_id,module,id);
CREATE TRIGGER prior_material_owner_check BEFORE INSERT ON prior_materials
WHEN NOT EXISTS (SELECT 1 FROM application_cycles WHERE id=NEW.first_cycle_id AND student_id=NEW.student_id)
BEGIN SELECT RAISE(ABORT,'Invalid initial cycle owner'); END;
CREATE TRIGGER prior_material_history_guard BEFORE UPDATE ON prior_materials
WHEN OLD.voided_at IS NOT NULL OR NEW.id<>OLD.id OR NEW.student_id<>OLD.student_id
 OR NEW.first_cycle_id<>OLD.first_cycle_id OR NEW.intake<>OLD.intake OR NEW.module<>OLD.module
 OR NEW.stored_name<>OLD.stored_name OR NEW.original_name<>OLD.original_name
 OR NEW.uploaded_at<>OLD.uploaded_at OR NEW.uploaded_by<>OLD.uploaded_by
 OR NEW.extracted_json<>OLD.extracted_json
 OR (OLD.reviewed_at IS NOT NULL AND (NEW.reviewed_at IS NOT OLD.reviewed_at
 OR NEW.reviewed_by IS NOT OLD.reviewed_by OR NEW.reviewed_json IS NOT OLD.reviewed_json OR NEW.kind<>OLD.kind))
BEGIN SELECT RAISE(ABORT,'Immutable prior material history'); END;
CREATE TRIGGER prior_material_no_delete BEFORE DELETE ON prior_materials
BEGIN SELECT RAISE(ABORT,'Void prior material instead'); END;
