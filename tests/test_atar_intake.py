"""Synthetic tests. No school data package or runtime is required."""
import hashlib
import json
import sqlite3
from types import SimpleNamespace
from unittest import TestCase, mock

import atar_intake as intake
import atar_results as ar


class IntakeTest(TestCase):
    def setUp(self):
        self.c = c = sqlite3.connect(":memory:")
        self.addCleanup(c.close)
        c.row_factory = sqlite3.Row
        c.executescript("""
          PRAGMA foreign_keys=ON;
          CREATE TABLE schools(id INTEGER PRIMARY KEY,school_name,website_url,suburb,postcode,state,deleted_at);
          CREATE TABLE school_academic_rankings(school_id,state,source_name,data_year,review_status);
          CREATE TABLE schema_migrations(version,name);
          INSERT INTO schema_migrations VALUES ('20261214_069','school_atar');
        """ + ar.SCHEMA)
        self.batch = []
        for i in range(1, 57):
            url = f"https://{i}.example.edu.au"
            c.execute("INSERT INTO schools VALUES (?,?,?,?,?,'VIC',NULL)", (i, str(i), url, 'A', '3000'))
            c.execute("INSERT INTO school_academic_rankings VALUES (?,'VIC','VCAA SSCAI',2026,'Confirmed')", (i,))
            metrics = []
            values = [('median','85'),('highest','99'),('≥95%','15'),('≥90%','33')]
            if i == 56:
                values.append(('≥80%','75'))
            for k,v in values:
                excerpt = f'Class of 2026. {k} {v}'
                metrics.append(dict(metric=k,value=v,scope='VCE',source_url=url,context_url=url,
                                    source_format='test',digest='a'*64,context_digest='b'*64,
                                    context='Class of 2026',excerpt=excerpt,format='test',
                                    evidence_sha256=hashlib.sha256(excerpt.encode()).hexdigest(),
                                    fetched='2026-12-14',published='2026-12-10'))
            self.batch.append(dict(id=i,name=str(i),suburb='A',postcode='3000',website=url,year=2026,metrics=metrics))
        c.commit()
        c.execute("BEGIN")
        self.raw = json.dumps(self.batch).encode()
        pin = mock.patch.object(intake,'MELBOURNE_2026',hashlib.sha256(self.raw).hexdigest())
        pin.start()
        self.addCleanup(pin.stop)

    def count(self):
        return self.c.execute('SELECT count(*) FROM atar_evidence').fetchone()[0]

    def test_no_direct_publish(self):
        self.assertEqual(intake.stage_melbourne_2026(self.c,self.raw),225)
        self.assertEqual(intake.stage_melbourne_2026(self.c,self.raw),0)
        self.assertEqual(self.count(),225)
        self.assertFalse(self.c.execute("SELECT 1 FROM atar_evidence WHERE status!='Pending'").fetchone())
        self.c.rollback()
        self.assertEqual(self.count(),0)

    def test_source_and_identity(self):
        for sql in ["UPDATE schools SET suburb='X' WHERE id=56",
                    "UPDATE schools SET website_url='https://invalid.example' WHERE id=56",
                    "UPDATE school_academic_rankings SET review_status='Rejected' WHERE school_id=56"]:
            self.c.execute('SAVEPOINT test')
            self.c.execute(sql)
            with self.assertRaises(ValueError):
                intake.stage_melbourne_2026(self.c,self.raw)
            self.assertEqual(self.count(),0)
            self.assertFalse(self.c.execute('SELECT 1 FROM atar_checks').fetchone())
            self.c.execute('ROLLBACK TO test')
            self.c.execute('RELEASE test')

    def test_pinned_batch_and_missing_migration(self):
        with self.assertRaises(ValueError):
            intake.stage_melbourne_2026(self.c,self.raw+b' ')
        self.c.execute('DELETE FROM schema_migrations')
        with self.assertRaises(ValueError):
            intake.stage_melbourne_2026(self.c,self.raw)
        self.assertEqual(self.count(),0)

    def test_partial_schema_unavailable(self):
        self.c.execute("DROP TABLE atar_review_history")
        self.assertFalse(ar.available(SimpleNamespace(one=lambda q:self.c.execute(q).fetchone())))

    def test_new_domain_is_bound_to_school_year_and_page(self):
        for sid,(name,sub,pc,old,page) in ar._2026_ANNOUNCEMENTS.items():
            self.c.execute("INSERT INTO schools VALUES (?,?,?,?,?,'VIC',NULL)",(sid,name,old,sub,pc))
            self.assertTrue(ar.trusted_source(self.c,sid,2026,page,old))
            self.assertFalse(ar.trusted_source(self.c,sid,2025,page,old))
            self.assertFalse(ar.trusted_source(self.c,sid,2026,page+'-other',old))
            self.assertFalse(ar.trusted_source(self.c,1,2026,page,old))
            self.c.execute("UPDATE schools SET postcode='0000' WHERE id=?",(sid,))
            self.assertFalse(ar.trusted_source(self.c,sid,2026,page,old))

    def test_review_conflict_cannot_be_overwritten(self):
        intake.stage_melbourne_2026(self.c,self.raw)
        ar.review(self.c,225,'Rejected','test','wrong source')
        with self.assertRaises(ValueError):
            intake.stage_melbourne_2026(self.c,self.raw)
        self.assertEqual(self.c.execute('SELECT status FROM atar_evidence WHERE id=225').fetchone()[0],'Rejected')
