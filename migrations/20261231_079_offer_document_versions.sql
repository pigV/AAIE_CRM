CREATE TABLE offer_document_version_links (
    version_offer_id INTEGER PRIMARY KEY REFERENCES offers(id) ON DELETE RESTRICT,
    primary_offer_id INTEGER NOT NULL UNIQUE REFERENCES offers(id) ON DELETE RESTRICT,
    linked_by INTEGER NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
    linked_at TEXT NOT NULL,
    CHECK(version_offer_id <> primary_offer_id)
);

CREATE TRIGGER offer_document_version_owner_check
BEFORE INSERT ON offer_document_version_links
WHEN NOT EXISTS (
    SELECT 1 FROM offers primary_offer
    JOIN offers version_offer ON version_offer.id=NEW.version_offer_id
        AND version_offer.student_id=primary_offer.student_id
        AND version_offer.application_cycle_id=primary_offer.application_cycle_id
    WHERE primary_offer.id=NEW.primary_offer_id
) OR EXISTS (
    SELECT 1 FROM offer_document_version_links
     WHERE version_offer_id=NEW.primary_offer_id OR primary_offer_id=NEW.version_offer_id
)
BEGIN
    SELECT RAISE(ABORT,'invalid Offer version ownership');
END;

CREATE TRIGGER offer_document_version_no_update
BEFORE UPDATE ON offer_document_version_links
BEGIN
    SELECT RAISE(ABORT,'Offer version links are immutable');
END;

CREATE TRIGGER offer_document_version_no_delete
BEFORE DELETE ON offer_document_version_links
BEGIN
    SELECT RAISE(ABORT,'Offer version links are immutable');
END;
