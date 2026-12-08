from pathlib import Path
import sys,subprocess
ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT))
from tools import staging_control
c=staging_control.prepare()
assert (c.admin_port,c.parent_port)==(19368,19369)
args=sys.argv[1:] or ['-B',str(ROOT/'tests/visa_feedback_20261208_runtime.py')]
raise SystemExit(subprocess.call(staging_control.command(c,*args),cwd=ROOT,env=staging_control.environment(c)))
