"""Separate public-only collector and offline importer. No service profile changes."""
from pathlib import Path
from tools import staging_control as s
import json,subprocess,sys,os,time,fcntl
from datetime import date


def collect(c,history,script="public_fetch.py", *, retry_keys=()):
    if script not in ("public_fetch.py","school_pages.py","official_fetch.py"):
        raise ValueError("未知采集器")
    folder=c.check(c.root/("public/official" if script=="official_fetch.py" else "public"))
    folder.mkdir(exist_ok=True)
    code=s.ROOT/"school_rankings"
    q=lambda p:json.dumps(str(p))
    lines=["(version 1)","(allow default)","(deny file-write*)",
        f'(allow file-write* (subpath {q(folder)}) (literal "/dev/null"))',
        '(deny file-read* (subpath "/Volumes") (subpath "/Users"))',
        f'(allow file-read* (subpath {q(folder)}) (subpath {q(code)}) (subpath {q(Path(s.PYTHON).parents[1])}))',
        '(deny network-inbound network-bind)','(deny process-exec)',
        f'(allow process-exec (literal {q(s.PYTHON)}) (literal {q(Path(s.PYTHON).resolve())}) (literal "/usr/bin/curl"))']
    for p in [*folder.parents,*Path(s.PYTHON).parents]:
        lines.append(f'(allow file-read-metadata (literal {q(p)}))')
    subprocess.run(["/usr/bin/sandbox-exec","-p","\n".join(lines),s.PYTHON,"-B","-s",str(code/script),
                    *(["--history"] if history else []),*(["--force"] if "--force" in sys.argv else [])],env={"HOME":str(folder),"TMPDIR":str(folder),"PATH":"/usr/bin:/bin",
                     "RANKING_RETRY_KEYS":json.dumps(sorted(retry_keys))},
                    cwd=folder,check=True,timeout=900 if script == 'school_pages.py' else 400)


def collect_official(c,history):
    # The network worker only receives approved public school identifiers.
    def offline(*args):
        subprocess.run(s.command(c,"-B","-m","school_rankings.official",*args),
                       env=s.environment(c),cwd=s.ROOT,check=True)
    offline("prepare",*(["--history"] if history else []))
    collect(c,history,"official_fetch.py")
    offline("consume")


def history_due(stamp, today):
    """Revisit older cohorts weekly even when the scheduled day was missed."""
    if not stamp.exists():
        return True
    last = date.fromisoformat(stamp.read_text().strip())
    return last > today or (today - last).days >= 7


def monthly_due(stamp,today):
    if not stamp.exists():
        return True
    last = date.fromisoformat(stamp.read_text().strip())
    return last > today or (last.year,last.month)!=(today.year,today.month)


def run_once(c, force=False, include_history=False, official_only=False):
    with c.check(c.root/"rankings/update.lock").open("a") as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        if official_only:
            collect_official(c,include_history)
            return
        today=date.today()
        due=c.check(c.root/"rankings/next-check.txt")
        if force or include_history or not due.exists() or date.fromisoformat(due.read_text())<=today:
            stamp=c.check(c.root/"rankings/last-history.txt")
            history=include_history or monthly_due(stamp, today)
            def audit(action):
                subprocess.run(s.command(c,"-B","-m","school_rankings.intake",action),
                               env=s.environment(c),cwd=s.ROOT,check=True)
            audit("start-cycle")
            failed=[]
            try:
                collect_official(c,history)
            except subprocess.SubprocessError as exc:
                print("官方采集未完成，保留旧值", str(exc), flush=True)
                failed.append("official_fetch.py")
            for script in ("public_fetch.py","school_pages.py"):
                try:
                    collect(c,history,script)
                except subprocess.SubprocessError as exc:
                    print(script, str(exc), flush=True)
                    failed.append(script)
            audit("finish-cycle")
            if failed:
                raise RuntimeError("采集器未完成 "+str(failed))
            if history:
                stamp.write_text(today.isoformat())
            from school_rankings.intake import next_due
            from school_rankings.cadence import next_check
            due.write_text(min(next_due(today),next_check(today,"QLD",today.year),
                               next_check(today,"NSW",today.year-2)).isoformat())


def main():
    c=s.load()
    if c.root!=s.ROOT/"STAGING_DATA" or c.read_roots or c.nas_write_roots:
        raise RuntimeError("需要纯本地隔离配置")
    official = "--official-only" in sys.argv
    watch = "--watch" in sys.argv and not official
    force, history = "--force" in sys.argv, "--history" in sys.argv
    while True:
        try:
            run_once(c, force, history, official)
        except (BlockingIOError, subprocess.SubprocessError, RuntimeError) as exc:
            if not watch:
                raise
            print("采集尚未完成，稍后重试", str(exc), flush=True)
        else:
            if not watch:
                return
            force = history = False
            if "--force" in sys.argv:
                sys.argv.remove("--force")
        # The review ledger and other scheduled jobs must remain accessible.
        time.sleep(3600)


if __name__=="__main__":
    main()

