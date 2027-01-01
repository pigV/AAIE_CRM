"""Run with python -m tools.school_ranking_weekly [--watch]. Staging only."""
import argparse
from datetime import datetime, timedelta
from hashlib import sha256
import fcntl
import json
import subprocess
import time

from school_rankings.official_fetch import write_json
from school_rankings.weekly import MELBOURNE, slot, due
from tools import staging_control as s
from tools.school_ranking_cycle import collect


def offline(c, action):
    subprocess.run(s.command(c, "-B", "-m", "school_rankings.weekly", action),
                   env=s.environment(c), cwd=s.ROOT, check=True, timeout=900)


COLLECTORS = ("official_fetch.py","public_fetch.py","school_pages.py")


def collector(source):
    if not source.startswith("https://"):
        return None
    if source.endswith(" · 官方采集"):
        return COLLECTORS[0]
    if source.endswith(" · 核准原件"):
        return None
    if " · " in source:
        return COLLECTORS[2]
    return COLLECTORS[1]


def retry_plan(report, previous, instant):
    """A receipt may be seen in both recovery and intake. The last observation wins."""
    outstanding = {i["source"]:i for i in previous.get("outstanding", [])}
    manual = list(previous.get("manual", []))
    attempt = previous.get("attempt",0)+1
    unlabelled = False
    for phase in ("recover","finish"):
        result = report[phase]
        if result["rejected_rows"]:
            manual.append(f"{phase} 拒收 {result['rejected_rows']} 条")
        changes = result.get("outcomes",result.get("attention",[]))
        if not changes and any(result["checks"].get(k) for k in ("Failed","Blocked")):
            unlabelled = True
        for row in changes:
            source = row.get("source") or ""
            if not source:
                unlabelled |= row["status"] in ("Failed","Blocked")
                continue
            # A timed-out collector may report a new per-source failure on retry.
            if phase=="recover" and previous and source not in outstanding:
                continue
            if row["status"] in ("Failed","Blocked"):
                outstanding[source] = row
            elif row["status"] in ("Checked","Pending","Updated","Unchanged"):
                outstanding.pop(source,None)
    keys = {}
    for source in outstanding:
        script = collector(source)
        if script:
            keys.setdefault(script,[]).append(sha256(source.encode()).hexdigest())
        else:
            manual.append(source)
    # A timed-out worker can leave stale receipts. Re-run its normal due set.
    for script in report["failed"]:
        keys[script] = previous.get("retry_keys",{}).get(script,[])
    if unlabelled:
        keys = {k:[] for k in COLLECTORS}
    retry_at = None
    if keys and attempt <= 3:
        retry_at = (instant+timedelta(hours=(1,6,24)[attempt-1])).isoformat()
    report.update(partial=bool(keys or manual),attempt=attempt,retry_at=retry_at,
                  retry_keys=keys,outstanding=list(outstanding.values()),
                  unlabelled=unlabelled, manual=sorted(set(manual)),
                  needs_review=bool(manual or (keys and not retry_at)))


def run(c, instant):
    if c.root != s.ROOT / "STAGING_DATA" or c.read_roots or c.nas_write_roots:
        raise RuntimeError("只允许独立本地排名环境")
    root = c.check(c.root / "rankings")
    if not c.check(root / "ledger.db").is_file():
        raise RuntimeError("缺少独立排名库")
    with c.check(root / "update.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        stamp = c.check(root / "weekly-last.json")
        last = json.loads(stamp.read_bytes()) if stamp.exists() else None
        if not due(last, instant):
            return None
        week = slot(instant).isoformat()
        offline(c, "recover")
        offline(c, "prepare")
        failed = []
        prior = last if last and last["week"]==week and last.get("partial") else {}
        jobs = prior.get("retry_keys") or {k:[] for k in COLLECTORS}
        for script, selectors in jobs.items():
            if script not in COLLECTORS:
                raise ValueError("采集器无效")
            try:
                if selectors:
                    collect(c, True, script, retry_keys=selectors)
                else:
                    collect(c, True, script)
            except (OSError, subprocess.SubprocessError):
                failed.append(script)
        targeted = prior.get("retry_keys") and not prior.get("unlabelled")
        offline(c, "retry" if targeted else "finish")
        report = dict(week=week, started=instant.isoformat(), failed=failed)
        for action in ("recover", "finish"):
            report[action] = json.loads(c.check(root / ("weekly-" + action + ".json")).read_bytes())
        report["new_rows"] = sum(report[k]["new_rows"] for k in ("recover","finish"))
        report["batches"] = report["recover"]["batches"] + report["finish"]["batches"]
        report["weekly_batches"] = list(dict.fromkeys(
            prior.get("weekly_batches",prior.get("batches",[])) + report["batches"]))
        report["weekly_new_rows"] = prior.get("weekly_new_rows",prior.get("new_rows",0))+report["new_rows"]
        retry_plan(report, prior, instant)
        write_json(c.check(root / ("weekly-" + week + "-attempt-" + str(report["attempt"]) + ".json")), report)
        write_json(c.check(root / ("weekly-" + week + ".json")), report)
        if failed:
            if len(failed)<len(COLLECTORS) or prior:
                write_json(stamp, report)
            raise RuntimeError("部分采集器未完成，已保留旧值 " + str(failed))
        write_json(stamp, report)
        return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--watch", action="store_true", help="每周一墨尔本时间 03:00 检查，错过时补跑一次")
    mode.add_argument("--plan", action="store_true", help="只读核对任务和覆盖范围，不联网、不写库")
    args = parser.parse_args()
    cfg = s.load()
    if args.plan:
        if cfg.root != s.ROOT / "STAGING_DATA" or cfg.read_roots or cfg.nas_write_roots:
            raise RuntimeError("只允许独立本地排名环境")
        from collections import Counter
        from school_rankings.school_pages import SITES, targets
        from school_rankings.cadence import active_year
        current = datetime.now(MELBOURNE)
        today = current.date()
        stamp = cfg.check(cfg.root / "rankings/weekly-last.json")
        last = json.loads(stamp.read_bytes()) if stamp.exists() else None
        print(json.dumps(dict(week=slot(current).isoformat(), zone=MELBOURNE.key,
            due=due(last,current), partial=bool(last and last.get("partial")),
            retry_at=(last or {}).get("retry_at"), needs_review=(last or {}).get("needs_review",False),
            outstanding=len((last or {}).get("outstanding",[])), cohort=active_year(today),
            sources=Counter(SITES[key][0] for key,y,url in targets(today,True)
                            if y==active_year(today))),ensure_ascii=False))
        return
    while True:
        try:
            print(json.dumps(run(cfg, datetime.now(MELBOURNE)), ensure_ascii=False), flush=True)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            if not args.watch:
                raise
            print("本次未完成，下次重试", str(exc), flush=True)
            time.sleep(3600)
            continue
        if not args.watch:
            return
        time.sleep(60)


if __name__ == "__main__":
    main()
