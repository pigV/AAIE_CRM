"""Standalone entries live only in the isolated ranking ledger's directory.

Positive keys are reserved for CRM snapshots. The negative key space is
deterministic across imports, including when an earlier year arrives later.
"""
from hashlib import sha256
import json
import unicodedata

from . import STATES, norm


def register(c, state, name, locality="", *, authority, evidence):
    if not c.in_transaction:
        raise RuntimeError("目录记录须与待审批次一起写入")
    state = state.strip().upper()
    name = " ".join(name.split())
    locality = " ".join(locality.split())
    if state not in STATES or not name or not evidence or not authority:
        raise ValueError("缺少学校来源或身份信息")
    if len(name) > 240 or len(locality) > 100:
        raise ValueError("学校或校区名称过长")
    key = [state, norm(unicodedata.normalize("NFKC", name)), norm(locality)]
    # Keep IDs within the exact integer range of spreadsheet and JS clients.
    sid = -1 - int(sha256(json.dumps(key).encode()).hexdigest()[:12], 16)
    for prior in c.execute("select id,name,suburb from directory where state=?", (state,)):
        if norm(prior[1]) != norm(name):
            continue
        if prior[0] == sid and norm(prior[2] or "") == norm(locality):
            return sid
        if prior[0] >= 0 or not prior[2] or not locality or norm(prior[2]) == norm(locality):
            raise ValueError("学校与现有目录重名，须先复核")
    c.execute("""insert into directory
        (id,name,state,sector,suburb,international,cricos,levels)
        values (?,?,?,'Unknown',?,NULL,'Unknown','Senior secondary')""",
        (sid, name, state, locality))
    return sid


def accessible(c, rows):
    """Unpublished standalone identities must not leak via selection controls."""
    allowed = {r["school"] for r in rows}
    return [s for s in c.execute("select * from directory order by state,name,suburb")
            if s["id"] > 0 or s["id"] in allowed]


def label(s):
    if s["id"] > 0:
        return s["name"]
    return " · ".join(x for x in (s["name"], s["suburb"], "独立目录") if x)


def international(s):
    if s["international"] is None:
        return "Unknown"
    return "Yes" if s["international"] else "No"

