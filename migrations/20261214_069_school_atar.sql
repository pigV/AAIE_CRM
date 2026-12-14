
CREATE TABLE IF NOT EXISTS atar_checks(
 school_id INTEGER NOT NULL REFERENCES schools(id), year INTEGER NOT NULL,
 checked TEXT NOT NULL, pages INTEGER NOT NULL, status TEXT NOT NULL,
 issues TEXT NOT NULL, PRIMARY KEY(school_id,year));
CREATE TABLE IF NOT EXISTS atar_evidence(
 id INTEGER PRIMARY KEY, school_id INTEGER NOT NULL REFERENCES schools(id),
 year INTEGER NOT NULL, scope TEXT NOT NULL, metric TEXT NOT NULL, value TEXT NOT NULL,
 source_url TEXT NOT NULL, digest TEXT NOT NULL, published TEXT NOT NULL, fetched TEXT NOT NULL,
 excerpt TEXT NOT NULL, flag TEXT NOT NULL, evidence_key TEXT NOT NULL UNIQUE,
 status TEXT NOT NULL DEFAULT 'Pending' CHECK(status IN ('Pending','Confirmed','Rejected','Superseded')),
 actor TEXT, reviewed TEXT);
CREATE UNIQUE INDEX IF NOT EXISTS atar_one_confirmed
 ON atar_evidence(school_id,year,scope,metric) WHERE status='Confirmed';
CREATE INDEX IF NOT EXISTS atar_by_school ON atar_evidence(school_id,year,status);
CREATE TABLE IF NOT EXISTS atar_review_history(
 id INTEGER PRIMARY KEY, evidence_id INTEGER NOT NULL REFERENCES atar_evidence(id),
 action TEXT NOT NULL, actor TEXT NOT NULL, stamp TEXT NOT NULL, reason TEXT NOT NULL);
