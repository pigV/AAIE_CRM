"""Batch-level release checks shared by the review action and read-only audit."""
from .review import IDENTITY, JUNIOR


def hold_reason(c, f):
    if f["issue"]:
        return f["issue"]
    if f["edition"] not in ("complete", "corrected"):
        return "临时数据"
    if f["school"] in IDENTITY or f["school"] in JUNIOR:
        return "校区或机构身份待核"
    if not f["url"] or not f["url"].startswith(("https://", "http://")):
        return "缺公开来源链接"
    if not c.execute("select 1 from directory where id=? and state=?",
                     (f["school"], f["state"])).fetchone():
        return "学校州别不一致"
    if f["scope"].endswith(" · 其他来源"):
        return "其他来源版本待复核"
    if c.execute("""select 1 from facts g join batches b on g.batch=b.id
            where g.school=? and g.year=? and g.metric=? and g.scope=?
              and g.source=? and g.id>? and g.issue=''
              and b.status in ('Pending','Approved')
              and (g.value<>? or g.total is not ?) limit 1""",
            tuple(f[k] for k in ("school","year","metric","scope","source","id","value","total"))).fetchone():
        return "同源同口径待审值冲突，请先复核较新版本"
    return ""


def inspect(c):
    from .views import read
    preview = read(c, True)
    released = {(r["school"], r["year"], r["metric"], r["scope"], r["source"]): r["id"]
                for r in read(c)}
    current = {r["id"] for r in preview}
    reasons = {}
    blocked = set()
    for f in c.execute("""select f.* from facts f join batches b on b.id=f.batch
              where b.status in ('Pending','Approved') and f.issue<>'未变化'"""):
        why = hold_reason(c, f)
        if not why and f["id"] not in current:
            why = "已被较新预览覆盖"
        if not why:
            old = released.get(tuple(f[k] for k in ("school","year","metric","scope","source")))
            if old != f["previous"]:
                why = "基线已变更"
        if why:
            reasons[f["id"]] = why
            blocked.add(f["batch"])
    for row in preview:
        if row["batch"] in blocked:
            reasons.setdefault(row["id"], "同批存在待核项")
    return preview, reasons
