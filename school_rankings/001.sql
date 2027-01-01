BEGIN IMMEDIATE;
CREATE TABLE IF NOT EXISTS directory(
 id INTEGER PRIMARY KEY, name TEXT NOT NULL, state TEXT NOT NULL, sector TEXT, city TEXT, region TEXT,
 suburb TEXT, postcode TEXT, international INTEGER, cricos TEXT, acara TEXT, levels TEXT);
CREATE INDEX IF NOT EXISTS school_acara ON directory(acara,state);
CREATE TABLE IF NOT EXISTS batches(
 id INTEGER PRIMARY KEY,digest TEXT UNIQUE NOT NULL,filename TEXT,raw BLOB,created TEXT,actor TEXT,
 status TEXT CHECK(status IN ('Pending','Approved','Rejected','Released','Reverted')));
CREATE TABLE IF NOT EXISTS sources(
 name TEXT PRIMARY KEY,kind TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS facts(
 id INTEGER PRIMARY KEY,batch INTEGER REFERENCES batches,school INTEGER REFERENCES directory,year INTEGER,
 state TEXT,metric TEXT,unit TEXT,scope TEXT,source TEXT REFERENCES sources,url TEXT,published TEXT,
 retrieved TEXT,total INTEGER,value REAL,edition TEXT,version INTEGER,previous INTEGER REFERENCES facts,
 raw TEXT,issue TEXT NOT NULL DEFAULT '',verification TEXT,created TEXT);
CREATE INDEX IF NOT EXISTS series ON facts(school,year,metric,scope,source);
CREATE INDEX IF NOT EXISTS batch_rows ON facts(batch,issue);
CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY,batch INTEGER REFERENCES batches,stamp TEXT,
 actor TEXT,action TEXT,reason TEXT);
CREATE TABLE IF NOT EXISTS runs(id INTEGER PRIMARY KEY,source TEXT,state TEXT,stamp TEXT,due TEXT,
 status TEXT,detail TEXT,batch INTEGER REFERENCES batches);
CREATE VIEW IF NOT EXISTS visible AS
 SELECT f.* FROM facts f JOIN batches b ON b.id=f.batch WHERE b.status='Released' AND f.issue=''
 AND NOT EXISTS (SELECT 1 FROM facts n JOIN batches k ON n.batch=k.id
 WHERE k.status='Released' AND n.previous=f.id AND n.issue='');
PRAGMA user_version=1;
COMMIT;
