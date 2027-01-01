"""Versioned school results. A managed reader never opens the review ledger."""
from contextlib import closing
from datetime import date
from functools import lru_cache
from hashlib import sha256
import json
from pathlib import Path
import re
import sqlite3
from urllib.parse import urlsplit

from . import STATES, UNITS, KINDS

VERSION = 3801
FIELDS = "id school year state metric unit scope source url retrieved total value edition version kind".split()
SCHOOL = "id name state sector city region suburb postcode international cricos levels".split()
SCHEMA = """
CREATE TABLE directory(id INTEGER PRIMARY KEY,name TEXT NOT NULL,state TEXT NOT NULL,
 sector TEXT,city TEXT,region TEXT,suburb TEXT,postcode TEXT,international INTEGER,cricos TEXT,levels TEXT);
CREATE TABLE results(id INTEGER PRIMARY KEY,school INTEGER NOT NULL REFERENCES directory(id),
 year INTEGER NOT NULL,state TEXT NOT NULL,metric TEXT NOT NULL,unit TEXT NOT NULL,
 scope TEXT NOT NULL,source TEXT NOT NULL,url TEXT NOT NULL,retrieved TEXT NOT NULL,total INTEGER,
 value REAL NOT NULL,edition TEXT NOT NULL CHECK(edition IN ('complete','corrected')),
 version INTEGER,kind TEXT NOT NULL,UNIQUE(school,year,state,metric,scope,source));
CREATE TABLE registration(school INTEGER REFERENCES directory(id),provider TEXT,course TEXT,
 PRIMARY KEY(school,provider,course));
CREATE TABLE metadata(stamp TEXT NOT NULL,channel TEXT NOT NULL);
"""


class Snapshot:
    """Keep the runtime's connection and its SQLite guard intact."""

    def __init__(self, db):
        self._db = db
        self.display_rows = None

    def execute(self, sql, parameters=()):
        return self._db.execute(sql, parameters)

    def close(self):
        self._db.close()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


def target():
    from staging_environment import ACTIVE
    if ACTIVE is None:
        return None
    folder = ACTIVE.root / 'ranking-public'
    if getattr(ACTIVE, 'mode', 'staging') == 'production':
        return folder, False
    if folder.exists() or folder.is_symlink():
        return folder, True
    return None


def check_fact(f):
    u = urlsplit(f['url'])
    if (u.scheme != 'https' or not u.hostname or u.username is not None
            or f['state'] not in STATES or f['kind'] not in KINDS
            or f['unit'] != UNITS.get(f['metric']) or f['edition'] not in ('complete','corrected')
            or f['scope'].endswith(' · 其他来源') or f['year'] < 2024
            or f['value'] < 0 or f['value'] >= float('inf')
            or (f['unit'] in ('%', '分') and f['value'] > 100)
            or (f['unit'] in ('位','人','项','条') and not float(f['value']).is_integer())
            or (f['unit'] == '位' and f['value'] < 1)):
        raise ValueError('不可发布的指标 ' + str(f['id']))


def fingerprint(p, limit):
    if not p.is_absolute() or p.resolve(strict=True) != p or not p.is_file():
        raise ValueError('快照路径无效')
    st = p.stat()
    if not 0 < st.st_size <= limit or st.st_nlink != 1:
        raise ValueError('快照大小或链接异常')
    return (st.st_dev,st.st_ino,st.st_size,st.st_mtime_ns,st.st_ctime_ns)


def connect_file(path):
    db = sqlite3.connect(path.as_uri() + '?mode=ro&immutable=1', uri=True)
    try:
        db.row_factory = sqlite3.Row
        db.execute('pragma trusted_schema=off')
        db.execute('pragma query_only=on')
        return Snapshot(db)
    except BaseException:
        db.close()
        raise


# Keep one immutable, fully verified publication. Never cache connections,
# user-specific HTML, the pointer or the outcome of permission checks.
@lru_cache(maxsize=1)
def verify(path, identity, digest, count, channel):
    if sha256(path.read_bytes()).hexdigest() != digest:
        raise ValueError('快照摘要不匹配')
    with closing(connect_file(path)) as c:
        if (c.execute('pragma user_version').fetchone()[0] != VERSION
                or c.execute('pragma integrity_check').fetchone()[0] != 'ok'
                or c.execute('pragma foreign_key_check').fetchone()
                or c.execute('select count(*) from results').fetchone()[0] != count or count < 1):
            raise ValueError('快照内容异常')
        schema = {r[0]:r[1] for r in c.execute("select name,sql from sqlite_master where sql is not null")}
        if schema != {sql.split()[2].split('(')[0]:sql.strip() for sql in SCHEMA.split(';') if sql.strip()}:
            raise ValueError('快照结构异常')
        if [r[0] for r in c.execute('select channel from metadata')] != [channel]:
            raise ValueError('发布渠道不匹配')
        if c.execute('select 1 from results r join directory d on d.id=r.school where r.state!=d.state').fetchone():
            raise ValueError('学校州别不符')
        rows = []
        for f in c.execute("select *, 'Released' as status from results"):
            check_fact(f)
            rows.append(f)
    # sqlite3.Row is immutable. Sorting in memory avoids a second full scan
    # and an on-disk temporary sort on the first page request.
    rows.sort(key=lambda r: (r["year"], r["id"]), reverse=True)
    return tuple(rows)


def resolve(folder, rehearsal):
    return _verified_snapshot(folder, rehearsal)[:2]


def _verified_snapshot(folder, rehearsal):
    if folder.resolve(strict=True) != folder:
        raise ValueError('发布目录无效')
    pointer = folder / 'current.json'
    fingerprint(pointer, 4096)
    manifest = json.loads(pointer.read_bytes())
    if not isinstance(manifest,dict) or manifest.get('enabled') is not True:
        raise ValueError('未启用')
    for name in ('current','previous'):
        try:
            entry = manifest[name]
            if entry['channel'] != 'release' and not (rehearsal and entry['channel']=='candidate'):
                continue
            digest = entry['sha256']
            if not re.fullmatch('[a-f0-9]{64}',digest):
                continue
            path = folder / (digest+'.sqlite3')
            identity = fingerprint(path, 128*1024*1024)
            rows = verify(path, identity, digest, entry['count'],entry['channel'])
            return path, identity, rows
        except (ValueError,KeyError,TypeError,OSError,sqlite3.Error):
            continue
    raise ValueError('无可用排名版本')


def open_snapshot(location):
    path, identity, rows = _verified_snapshot(*location)
    db = connect_file(path)
    try:
        if identity != fingerprint(path,128*1024*1024):
            raise ValueError('快照已变更')
        db.display_rows = rows
        return db
    except Exception:
        db.close()
        raise


def registry(c):
    regs = {}
    for sid,provider,course in c.execute('select * from registration'):
        regs.setdefault(sid,('已核对',[]))[1].append(dict(provider=provider,course=course))
    return c.execute('select stamp from metadata').fetchone()[0],regs
