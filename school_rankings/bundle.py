"""Offline staging export. Neither activation nor a production connection is provided."""
from collections import Counter
from contextlib import closing
from hashlib import sha256
import json
import sqlite3

from . import connect, ROOT
from .catalog import accessible
from .registration import registry
from .snapshot import SCHEMA, VERSION, FIELDS, SCHOOL, check_fact
from .views import read


def pack(db, evidence, folder, *, channel='candidate'):
    if channel not in ('candidate','release'):
        raise ValueError('未知发布渠道')
    if folder.resolve() != folder or folder.exists():
        raise ValueError('需要新的独立输出目录')
    facts = read(db)
    if not facts:
        raise ValueError('没有已审核并发布的指标')
    batches = Counter(f['batch'] for f in facts)
    audit = {}
    for bid in sorted(batches):
        events = list(db.execute("""select action,actor from events where batch=?
                       and action in ('Approved','Released','Reverted') order by id""",(bid,)))
        if ([r[0] for r in events[-2:]] != ['Approved','Released'] or
                any(not r[1] or (channel=='release' and not str(r[1]).isdigit()) for r in events[-2:])):
            raise ValueError(f'批次 {bid} 缺少有效审核，演练记录不可正式发布')
        audit[bid] = batches[bid]
    for f in facts:
        check_fact(f)
    schools = accessible(db, facts)
    stamp, regs = registry(schools, evidence)
    if not stamp:
        raise ValueError('缺少核对日期')
    with closing(sqlite3.connect(':memory:')) as out:
        out.executescript(SCHEMA)
        out.execute('pragma user_version='+str(VERSION))
        out.execute('insert into metadata values(?,?)',(stamp,channel))
        for table, cols, data in [('directory',SCHOOL,schools),('results',FIELDS,facts)]:
            placeholders = ','.join('?' for _ in cols)
            out.executemany('insert into '+table+' values('+placeholders+')',
                            (tuple(f[k] for k in cols) for f in data))
        entries = sorted({(sid,r['provider'],r['course']) for sid,(status,sites) in regs.items()
                          if status=='已核对' for r in sites})
        out.executemany('insert into registration values(?,?,?)',entries)
        out.commit()
        data = out.serialize()
    digest = sha256(data).hexdigest()
    entry = dict(channel=channel,sha256=digest,count=len(facts))
    folder.mkdir()
    dest = folder/(digest+'.sqlite3')
    with dest.open('xb') as stream:
        stream.write(data)
    dest.chmod(0o444)
    # Ship a disabled descriptor. Only an authorised installer may switch current.json.
    with (folder/'descriptor.json').open('x') as f:
        json.dump(dict(enabled=False,current=entry),f)
    from .snapshot import verify, fingerprint
    verify(dest,fingerprint(dest,128*1024*1024),digest,len(facts),channel)
    return dict(entry=entry, batches=audit,registry=stamp, schools=len({r['school'] for r in facts}))


def main():
    from argparse import ArgumentParser
    from datetime import datetime, timezone
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('--release',action='store_true')
    args = parser.parse_args()
    with closing(connect()) as db:
        db.execute('begin')
        output = ROOT / ('bundle-'+datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%f'))
        report = pack(db,ROOT,output,channel='release' if args.release else 'candidate')
        print(output,json.dumps(report,ensure_ascii=False))


if __name__=='__main__':
    main()
