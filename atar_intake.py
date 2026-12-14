"""Pending-only first intake. The caller owns the database and transaction.

No network, file selection, migration, approval, or automatic startup action.
"""
from collections import defaultdict
from hashlib import sha256
import json
import re

import atar_results as results


# Fingerprint of the audited, locally retained file. It is not read from the payload.
MELBOURNE_2026 = "3f70104e6b584072397c18f466e3196c20b49780d33930d5b6a0a9802c6a33ed"


def require(condition, message):
    if not condition:
        raise ValueError(message)


def _validate_school(conn, school):
    sid = school["id"]
    identity = conn.execute("""
        SELECT s.school_name,s.suburb,s.postcode,s.website_url
        FROM schools s WHERE s.id=? AND s.deleted_at IS NULL AND s.state='VIC'
        AND EXISTS (SELECT 1 FROM school_academic_rankings a WHERE a.school_id=s.id
                    AND a.state='VIC' AND a.source_name='VCAA SSCAI'
                    AND a.review_status='Confirmed' AND a.data_year=2026)
    """, (sid,)).fetchone()
    require(identity and tuple(identity[:3]) == (school["name"], school["suburb"], school["postcode"]),
            f"学校身份或 VCAA 关联变化 #{sid}")
    return identity[3]


def _validate_metrics(conn, school, website):
    sid = school["id"]
    groups = defaultdict(dict)
    for m in school["metrics"]:
        scope, metric, value = m["scope"], m["metric"], m["value"]
        require(metric not in groups[scope], f"重复指标 #{sid}")
        groups[scope][metric] = value
        results.validate(metric, value)
        require(results.trusted_source(conn, sid, 2026, m["source_url"], website)
                and results.school_url(m["context_url"], school["website"]),
                f"学校来源不匹配 #{sid}")
        require("2026" in m["context"] and re.fullmatch("[0-9a-f]{64}", m["context_digest"])
                and sha256(m["excerpt"].encode()).hexdigest() == m["evidence_sha256"],
                f"缺少届别或来源证据 #{sid}")
    for values in groups.values():
        results.consistency(values)


def _pending(conn, sid, m):
    fields = ("value", "source_url", "digest", "excerpt", "published", "fetched")
    key = (sid, 2026, m["scope"], m["metric"])
    flag = m["format"] + " · " + m["context"]
    existing = conn.execute("""
        SELECT value,source_url,digest,excerpt,published,fetched,flag,status
        FROM atar_evidence WHERE school_id=? AND year=? AND scope=? AND metric=?
    """, key).fetchall()
    if existing:
        require(len(existing) == 1 and existing[0][-1] in ("Confirmed", "Pending")
                and tuple(existing[0][:-1]) == tuple(m[f] for f in fields) + (flag,),
                f"已存在不同或已处理的记录，停止导入 #{sid}")
        return 0
    page = dict(url=m["source_url"], sha=m["digest"], text=m["excerpt"], published=m["published"])
    results.propose(conn, *key, m["value"], page, m["fetched"], m["excerpt"], flag)
    return 1


def stage_melbourne_2026(conn, raw):
    """Stage only this audited batch. Use inside a caller-owned write transaction."""
    require(conn.in_transaction and conn.execute("PRAGMA foreign_keys").fetchone()[0],
            "必须在启用外键的事务内运行")
    require(sha256(raw).hexdigest() == MELBOURNE_2026, "核验包指纹不符")
    batch = json.loads(raw)
    require(len(batch) == len({s["id"] for s in batch}) == 56
            and sum(len(s["metrics"]) for s in batch) == 225, "首批清单不完整")
    require(conn.execute("SELECT 1 FROM schema_migrations WHERE version=? AND name=?",
                         ("20261214_069", "school_atar")).fetchone(), "缺少 ATAR 迁移")
    inserted = 0
    conn.execute("SAVEPOINT melbourne_atar_intake")
    try:
        for school in batch:
            sid = school["id"]
            require(school["year"] == 2026 and school["metrics"], "届别或指标不符")
            website = _validate_school(conn, school)
            _validate_metrics(conn, school, website)
            issues = set()
            urls = set()
            for m in school["metrics"]:
                urls.update((m["source_url"], m["context_url"]))
                if m["source_url"] != m["context_url"]:
                    issues.add(("届别依据", m["context_url"]))
                inserted += _pending(conn, sid, m)
            checked = max(m["fetched"] for m in school["metrics"])
            conn.execute("""INSERT INTO atar_checks(school_id,year,checked,pages,status,issues)
                            VALUES(?,2026,?,?,'待复核',?)
                            ON CONFLICT(school_id,year) DO NOTHING""",
                         (sid, checked, len(urls), json.dumps(sorted(issues), ensure_ascii=False)))
        require(inserted in (0, 225), "批次部分存在，须核对后再导入")
    except BaseException:
        conn.execute("ROLLBACK TO melbourne_atar_intake")
        conn.execute("RELEASE melbourne_atar_intake")
        raise
    conn.execute("RELEASE melbourne_atar_intake")
    return inserted
