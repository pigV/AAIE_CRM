SELECT CASE WHEN
    (SELECT count(*) FROM sqlite_master
      WHERE type='table' AND name='offer_document_version_links')=1
    AND (SELECT count(*) FROM sqlite_master WHERE type='trigger'
         AND name IN ('offer_document_version_owner_check','offer_document_version_no_update',
                      'offer_document_version_no_delete'))=3
    AND NOT EXISTS (
        SELECT 1 FROM offer_document_version_links l
        JOIN offers primary_offer ON primary_offer.id=l.primary_offer_id
        JOIN offers version_offer ON version_offer.id=l.version_offer_id
        WHERE primary_offer.student_id<>version_offer.student_id
           OR primary_offer.application_cycle_id IS NULL
           OR primary_offer.application_cycle_id IS NOT version_offer.application_cycle_id
    )
THEN 1 ELSE 0 END;
