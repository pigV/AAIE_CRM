"""Weekly school-results intake. Only append pending batches to the staging ledger."""
from collections import Counter
from contextlib import closing
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
import sqlite3
import sys

from . import ROOT, connect, stage
from .increment import checkpoint, summarize, write_priorities
from .official_fetch import write_json

MELBOURNE = ZoneInfo("Australia/Melbourne")


def slot(instant):
    if instant.tzinfo is None:
        raise ValueError("需要带时区的时间")
    local = instant.astimezone(MELBOURNE)
    monday = local.date() - timedelta(days=local.weekday())
    if local.weekday() == 0 and local.hour < 3:
        monday -= timedelta(days=7)
    return monday


def due(report, instant):
    if not report:
        return instant.astimezone(MELBOURNE).weekday() != 0 or instant.astimezone(MELBOURNE).hour >= 3
    week = slot(instant).isoformat()
    if report["week"] != week:
        return report["week"] < week
    if report.get("partial"):
        # A partial stamp written before source retries existed gets a catch-up.
        if "retry_at" not in report:
            return True
        retry = report.get("retry_at")
        return bool(retry and instant >= datetime.fromisoformat(retry))
    return False


def backup(c, folder):
    folder.mkdir(exist_ok=True)
    if folder.resolve() != folder:
        raise ValueError("备份目录异常")
    target = folder / (datetime.now(MELBOURNE).isoformat(timespec="microseconds").replace(":", "-") + "-" + str(checkpoint(c)[0]) + ".db")
    with target.open("xb"):
        pass
    with closing(sqlite3.connect(target)) as copy:
        c.backup(copy)
        if copy.execute("pragma integrity_check").fetchone()[0] != "ok":
            raise ValueError("排名备份校验失败")
    return target.name


def import_delta(c, root, collect):
    """Simulate all receipts in memory. Re-validate each new submission against live staging."""
    start = checkpoint(c)
    last = c.execute("select coalesce(max(id),0) from batches").fetchone()[0]
    result = dict(backup=None, batches=[], checks={}, rejected_rows=0)
    with closing(sqlite3.connect(":memory:")) as trial:
        trial.row_factory = sqlite3.Row
        c.backup(trial)
        trial.execute("pragma foreign_keys=on")
        collect(trial)
        result["checks"] = dict(Counter(r[0] for r in trial.execute(
            "select status from runs where id>?", (start[1],))))
        result["outcomes"] = [dict(r) for r in trial.execute(
            "select state,source,stamp,status,due from runs where id>? order by id",(start[1],))]
        result["attention"] = [dict(r) for r in trial.execute(
            """select state, source, stamp, status, detail from runs
               where id>? and status in ('Failed','Blocked','Pending') order by id""",
            (start[1],))]
        # Do not write check-only events, unchanged rows or empty runs to the ranking database.
        for b in trial.execute("select * from batches where id>? order by id", (last,)):
            if b["status"] != "Pending":
                raise ValueError("仅允许追加待审数据")
            if not result["backup"]:
                result["backup"] = backup(c, root / "weekly-backups")
            bid, changes = stage(c, b["filename"], b["raw"], b["actor"])
            if bid and not any(row[-1] == "批次已存在" for row in changes):
                result["batches"].append(bid)
                result["rejected_rows"] += sum(row[-1] not in ("新增","更正","未变化") for row in changes)
    return result


def prepare():
    from .official import prepare as plan
    with closing(connect()) as c:
        today = datetime.now(MELBOURNE).date()
        write_priorities(c, ROOT, today)
        plan(c, ROOT.parent / "public" / "official", today, True)


def consume(recover=False, retry=False):
    from . import bridge, school_import, official, intake
    def process(db):
        if recover or retry:
            bridge.consume(db)
            school_import.consume(db, ROOT)
            official.consume(db, ROOT)
        else:
            intake.check(db, True)

    with closing(connect(True)) as c:
        start = checkpoint(c)
        result = import_delta(c, ROOT, process)
        summary = summarize(c, start, ROOT, datetime.now(MELBOURNE).date())
        summary.update(result)
        summary["phase"] = "recover" if recover else "finish"
        write_json(ROOT / ("weekly-" + summary["phase"] + ".json"), summary)
        write_json(ROOT / "latest-increment.json", {k:v for k,v in summary.items() if k!="attention"})


if __name__ == "__main__":
    {"prepare": prepare, "retry": lambda: consume(retry=True), "recover": lambda: consume(True), "finish": consume}[sys.argv[1]]()
