"""School-published ATAR evidence. Collection never publishes or modifies VCAA rows."""
from datetime import datetime, timezone
from hashlib import sha256
from urllib.parse import urlsplit
from pathlib import Path
import json
import re

LABELS = {'median':'中位数','average':'平均值','highest':'最高 ATAR','perfect':'99.95 人数',
          'recipients':'获 ATAR 人数','cohort':'毕业班人数','participation':'参与率'}
for threshold in (99, 95, 90, 80):
    for op in ('≥','>'):
        for unit in ('人','%'):
            LABELS[f'{op}{threshold}{unit}'] = f'{op}{threshold} '+('人数' if unit=='人' else '比例')
SCOPES = ('学校公布合计','VCE','VCE + IB','女生','男生')
SCHEMA = (Path(__file__).resolve().parent / "migrations" / "20261214_069_school_atar.sql").read_text()


def school_url(url, website):
    try:
        site = urlsplit(website if '://' in website else 'https://'+website).hostname
        source = urlsplit(url)
        return (source.scheme=='https' and site and source.hostname and
                source.hostname.removeprefix('www.')==site.removeprefix('www.') and
                not source.username and not source.password and source.port in (None,443)
                and not re.search(r'[\s\\\x00-\x1f]',url))
    except ValueError:
        return False


# Only these two checked 2026 announcements moved domains. Keep the directory
# URL intact. Re-check the live school identity at proposal AND approval.
_2026_ANNOUNCEMENTS = {
    840: ("Sacre Coeur", "GLEN IRIS", "3146", "https://www.sac.vic.edu.au",
          "https://www.sacrecoeur.vic.edu.au/learning/vce-results"),
    854: ("The Peninsula School", "Mount Eliza", "3930", "https://www.tps.vic.edu.au",
          "https://www.peninsulagrammar.vic.edu.au/VCE-Results-2026/"),
}


def trusted_source(c, sid, year, url, website):
    if school_url(url, website):
        return True
    expected = _2026_ANNOUNCEMENTS.get(sid)
    if not expected or int(year) != 2026 or (website, url) != expected[3:]:
        return False
    identity = c.execute(
        "SELECT school_name,suburb,postcode FROM schools "
        "WHERE id=? AND state='VIC' AND deleted_at IS NULL AND website_url=?",
        (sid, website),
    ).fetchone()
    return bool(identity and tuple(identity) == expected[:3])


def validate(metric, value):
    if metric not in LABELS or not re.fullmatch(r'\d{1,5}(?:\.\d{1,3})?', value):
        raise ValueError('未知指标或数值')
    if metric in ('median','highest','average'):
        if float(value)>99.95:
            raise ValueError('ATAR 超出范围')
    elif metric=='participation' or metric.endswith('%'):
        if float(value)>100:
            raise ValueError('比例超出范围')
    elif not value.isdigit():
        raise ValueError('人数必须是整数')


def clean(s):
    return ' '.join(s.split())


def extract(text):
    """Propose literal values only. Keep bounds and units separate. Never derive a denominator."""
    n = r'(\d{1,3}(?:\.\d{1,3})?)'
    link = r'\s*(?:(?:of|was|is|score|for (?:the )?(?:class|cohort)|at|:|=)\s*){0,4}'
    patterns = {
        'median': r'\bmedian ATAR\b(?: for [A-Za-z ]{2,50}? (?=was|is))?'+link+n,
        'average': r'\b(?:average|mean) ATAR\b'+link+n,
        'highest': r'\b(?:highest (?:possible )?(?:Australian Tertiary Admission Rank \()?ATAR|(?:school |college )?dux\b[^.!?]{0,75}?\bATAR)\b\)?'+link+n,
        'participation': r'\bATAR participation(?: rate)?'+link+n+r'\s*%',
        'recipients': r'\b(\d{1,4}) students (?:who )?(?:received|obtained|were awarded) an ATAR(?=[.,;]|$)',
        'cohort':r'\b(\d{1,4}) (?:Year 12 students|Year 12 graduates)\b',
        'perfect':r'(?<![\d.])\b(\d+|one|two|three|four|five|six|seven|eight|nine|ten) (?:(?!(?:one|two|three|four|five|six|seven|eight|nine|ten)\b)\w+ )?students (?:achieved|attained|received) (?:the |a |an )?(?:highest possible |perfect )?(?:Australian Tertiary Admission Rank \()?ATAR\)? of 99\.95\b'
    }
    words = 'zero one two three four five six seven eight nine ten'.split()
    text = clean(text)
    if len(re.findall(r'\b0\s*(?:%|students|perfect|highest|median)',text,re.I))>=3 and re.search(r'median atar(?: score)?\s+0(?!\.)',text,re.I):
        return  # uninitialised animation counters
    for metric, pattern in patterns.items():
        for m in re.finditer(pattern+r'(?![\d.]?\d)', text, re.I):
            if metric in ('recipients','cohort') and re.search(r'(?:year|almost|approximately|about|over)\s*$',text[max(0,m.start()-20):m.start()],re.I):
                continue
            if metric in ('recipients','cohort') and re.fullmatch('20[0-9]{2}', m[1]):
                continue
            if metric=='highest' and re.search('accessit|runner.up|proxime',text[max(0,m.start()-38):m.start()],re.I):
                continue
            if metric=='cohort' and re.match(r'\s+(?:who|with|receiv|attain|achiev|scor|earning|were)', text[m.end():],re.I):
                continue
            value = m[1].lower()
            if value in words:
                value = str(words.index(value))
            yield metric, value, text[max(0,m.start()-75):m.end()+55]
    # Common school result layouts. Keep the original excerpt even for paired units.
    for m in re.finditer(r'\b(\d+(?:\.\d+)?)\s*(?:%|per cent)\s*\((\d+) students\) [^.;%\d]{0,45}?(?:an ATAR|a rank) of (99|95|90|80)(?:\+| or (?:better|above))',text,re.I):
        if 'atar' in text[max(0,m.start()-160):m.end()].lower():
            for unit, value in [('%',m[1]),('人',m[2])]:
                yield '≥'+m[3]+unit,value,text[max(0,m.start()-70):m.end()+30]
    for m in re.finditer(r'\b(\d+) students\s*\((\d+(?:\.\d+)?)%\) [^.;%\d]{0,45}?ATARS?\s+(?:of )?(above )?(99|95|90|80)(\+| or above| and above)?(?![\d.]\d)',text,re.I):
        if m[3] or m[5]:
            yield ('>' if m[3] else '≥')+m[4]+'人',m[1],text[max(0,m.start()-45):m.end()+30]
    # Avoid crossing sentences, previous thresholds, or the start of another statistic.
    pattern = (r'(?<![\d.])(\d{1,4}(?:\.\d+)?)\s*(%|per ?cent\b|(?:of (?:our|the) |(?-i:[A-Z]{2,6}) )?students?\b)'
               r'([^.;\d%]{0,90}?)\b(?:ATARs?|rank|score)\b\s*(?:of\s*)?'
               r'(above|over|greater than|>|≥|at least)?\s*(99|95|90|80)(?:\.0+)?(?!\d|\.\d)'
               r'(\+|\s+(?:or|and)\s+(?:above|higher|better|more))?')
    for m in re.finditer(r'Students achieving an ATAR of (99|95|90|80)\+\s*(\d+(?:\.\d+)?)%', text,re.I):
        yield '≥'+m[1]+'%',m[2],text[m.start():m.end()]
    for m in re.finditer(pattern, text, re.I):
        if re.search(r'\b(?:top|study score|year|atar of \d\d\+)\s*$',text[max(0,m.start()-32):m.start()],re.I):
            continue
        if re.match(r'\s*\d+(?:\.\d+)?%\s*students achieving',text[m.end():],re.I):
            continue
        if not (m[4] or m[6]) or not re.search('ATAR',m[0],re.I):
            continue
        if re.search(r'\b(?:year|more than|over|approximately|almost|nearly|around|less than|just under)\s*$', text[max(0,m.start()-22):m.start()],re.I):
            continue
        op = '>' if m[4] and m[4].lower() not in ('≥','at least') else '≥'
        yield op+m[5]+('人' if 'student' in m[2].lower() else '%'), m[1], text[max(0,m.start()-70):m.end()+60]


def result_years(text):
    # The publication timestamp and the web address are deliberately excluded.
    a = r'(?:class of|cohort of|VCE (?:results|achievements)(?: for)?|annual report(?: to the school community)?(?: for)?)\s*(20\d\d)\b'
    b = r'\b(20\d\d)\s+(?:school annual report|annual report|(?:year 12 |VCE )?(?:results|cohort|dux|graduates)|(?-i:[A-Z]{2,6}) dux|VCE (?:results|achievements))\b'
    return set(re.findall(a, text, re.I)+re.findall(b, text, re.I))


def propose(c, sid, year, scope, metric, value, page, stamp, excerpt, flag=''):
    validate(metric, value)
    school = c.execute("SELECT website_url FROM schools WHERE id=? AND deleted_at IS NULL AND state='VIC'",(sid,)).fetchone()
    if not school or not trusted_source(c, sid, year, page['url'], school[0]):
        raise ValueError('来源与学校不匹配')
    if not re.fullmatch('[a-f0-9]{64}',page['sha']) or not 2000<=int(year)<=2099:
        raise ValueError('来源指纹或届别无效')
    if not (scope in SCOPES or re.fullmatch(r'校区 · [\w .-]{1,50}',scope)):
        raise ValueError('请注明校区或分组')
    if not excerpt.strip() or len(excerpt)>650 or clean(excerpt) not in clean(page['text']):
        raise ValueError('原文证据缺失')
    key = sha256(json.dumps([sid,int(year),scope,metric,value,page['url'],clean(excerpt)]).encode()).hexdigest()
    c.execute("""INSERT INTO atar_evidence(school_id,year,scope,metric,value,source_url,digest,published,
        fetched,excerpt,flag,evidence_key) VALUES(?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(evidence_key) DO NOTHING""",
        (sid,int(year),scope,metric,value,page['url'],page['sha'],page.get('published',''),stamp,excerpt,flag,key))
    return c.execute('select id from atar_evidence where evidence_key=?',(key,)).fetchone()[0]


def ingest(c, d):
    sid = d['id']
    years = d['years']
    if len(years)!=3 or years!=[str(int(years[0])-i) for i in range(3)]:
        raise ValueError('年度范围异常')
    found = {y:0 for y in years}
    notes = {y:[] for y in years}
    counts = dict(found)
    distinct = set()
    for page in d['pages']:
        text = clean(page['text'])
        labels = result_years(text)
        if len(labels)>1:
            lead = re.split(r'Tertiary Destinations|University Destinations|This represents an? [\d.]+% increase on',text,flags=re.I)[0]
            if len(result_years(lead))==1 and re.search(r'Class of 20\d\d VCE highlights',lead,re.I):
                text,labels = lead,result_years(lead)
        if not labels and not page.get('ocr') and not re.search(r'\bATARs?\b',text,re.I) and not page['media']:
            continue
        if len(labels)!=1:
            for y in years:
                if y in labels or not labels:
                    notes[y].append(['年份待核' if text else '图片待核',page['url']])
            continue
        year = labels.pop()
        if year not in years:
            continue
        found[year]+=1
        page_count = counts[year]
        if page['media']:
            notes[year].append(['海报待核',page['url']])
        for metric,value,excerpt in extract(text):
            try:
                validate(metric,value)
            except ValueError:
                continue
            key = year, metric, value, clean(excerpt)
            if key in distinct:
                continue
            distinct.add(key)
            flags = []
            if page.get('ocr'):
                flags.append('海报 OCR')
            if page['pdf']:
                flags.append('PDF 排版')
            if re.search(r'\bIB\b|baccalaureate|campus|girls|boys|male|female',text,re.I):
                flags.append('分组或课程')
            if re.search(r'\b20\d\d\b', re.sub(year, '',excerpt)):
                flags.append('跨年')
            propose(c,sid,year,'学校公布合计',metric,value,page,d['fetched'],excerpt,' · '.join(flags))
            counts[year]+=1
        if counts[year]==page_count:
            notes[year].append(['未能提取结构化数据',page['url']])
    for year in years:
        status = ('待复核' if counts[year] else '原文待核' if found[year] or notes[year]
                  else '访问异常' if not any(u.endswith('/') and u not in {e[0] for e in d['errors']} for u in d['checked'])
                  else '暂未定位')
        issues = notes[year]+[['访问失败 '+msg[:50],u] for u,msg in d['errors'] if not u.endswith(('robots.txt','sitemap.xml'))]
        c.execute("""INSERT INTO atar_checks VALUES(?,?,?,?,?,?) ON CONFLICT(school_id,year) DO UPDATE SET
              checked=excluded.checked,pages=excluded.pages,status=excluded.status,issues=excluded.issues
              WHERE excluded.checked>=atar_checks.checked""",
              (sid,int(year),d['fetched'],found[year],status,json.dumps(issues,ensure_ascii=False)))


def consistency(values):
    for left,right in [('median','highest'),('average','highest'),('recipients','cohort')]:
        if left in values and right in values and float(values[left])>float(values[right]):
            raise ValueError('人数或最高分与已确认指标冲突')
    for op in ('≥','>'):
        for unit in ('%','人'):
            keys = [op+str(k)+unit for k in (99,95,90,80)]
            if unit=='人':
                keys = ['perfect']+keys+['recipients','cohort']
            seq = [float(values[k]) for k in keys if k in values]
            if sorted(seq)!=seq:
                raise ValueError('高分人数或比例与已确认指标冲突')
    if float(values.get('perfect',0)) and float(values.get('highest',99.95))<99.95:
        raise ValueError('最高分与 99.95 人数冲突')


def review(c, eid, action, actor, reason, scope=None):
    """Within caller transaction. Require explicit replacement of previous confirmed evidence."""
    if not c.in_transaction or action not in ('Confirmed','Rejected','Replace') or not actor or not reason.strip():
        raise ValueError('需要审核人、操作和审核依据')
    row = c.execute("""SELECT e.school_id,e.year,e.scope,e.metric,e.value,e.source_url,s.website_url
        FROM atar_evidence e JOIN schools s ON s.id=e.school_id WHERE e.id=? AND e.status='Pending'
        AND s.deleted_at IS NULL AND s.state='VIC'""",(eid,)).fetchone()
    if not row:
        raise ValueError('该记录已处理或已失效')
    sid,year,orig,metric,value,url,site = row
    scope = scope or orig
    stamp = datetime.now(timezone.utc).isoformat()
    if action!='Rejected':
        validate(metric,value)
        if not trusted_source(c, sid, year, url, site) or not (scope in SCOPES or re.fullmatch(r'校区 · [\w .-]{1,50}',scope)):
            raise ValueError('请复核学校网址或分组')
        prior = {k:(i,v) for i,k,v in c.execute("""SELECT id,metric,value FROM atar_evidence
            WHERE school_id=? AND year=? AND scope=? AND status='Confirmed'""",(sid,year,scope))}
        if (metric in prior)!=(action=='Replace'):
            raise ValueError('已有记录须明确选择替换，请刷新后核对')
        consistency({**{k:v for k,(_,v) in prior.items()},metric:value})
        if metric in prior:
            old = prior[metric][0]
            c.execute("UPDATE atar_evidence SET status='Superseded' WHERE id=?",(old,))
            c.execute('INSERT INTO atar_review_history VALUES(NULL,?,?,?,?,?)',(old,'Superseded',actor,stamp,reason))
    c.execute("UPDATE atar_evidence SET status=?,scope=?,actor=?,reviewed=? WHERE id=?",
              ('Rejected' if action=='Rejected' else 'Confirmed',scope,actor,stamp,eid))
    c.execute('INSERT INTO atar_review_history VALUES(NULL,?,?,?,?,?)',(eid,action,actor,stamp,reason))


def available(db):
    return bool(db.one("SELECT 1 FROM sqlite_master WHERE type='table' "
                       "AND name IN ('atar_evidence','atar_checks','atar_review_history') "
                       "GROUP BY type HAVING COUNT(*)=3"))


def snapshot(db, sid):
    """Only public metrics and provenance. Never copy review notes or student excerpts."""
    if not available(db):
        return []
    rows = db.all("""SELECT e.year,e.scope,e.metric,e.value,e.source_url,e.published
        FROM atar_evidence e JOIN schools s ON s.id=e.school_id
        WHERE e.school_id=? AND e.status='Confirmed' AND s.state='VIC' AND s.deleted_at IS NULL
        ORDER BY year DESC,scope,metric""",(sid,))
    years = sorted({r['year'] for r in rows},reverse=True)[:3]
    return [dict(r) for r in rows if r['year'] in years]


def authenticated_review(c, user, form):
    from security import safe_compare, is_expired
    actor = c.execute("""SELECT u.id,s.csrf_token,s.expires_at FROM sessions s
        JOIN users u ON s.user_id=u.id JOIN roles r ON u.role_id=r.id
        WHERE s.token=? AND r.name='Admin' AND u.is_active=1 AND u.deleted_at IS NULL""",
        (user.get('_session_token') or '',)).fetchone()
    if (not actor or actor[0]!=user.get('id') or not form.get('csrf') or
            not safe_compare(str(actor[1]),str(form['csrf'])) or is_expired(actor[2])):
        raise PermissionError('请管理员重新登录并确认')
    if form.get('decision')!='Rejected' and not str(form.get('scope','')).strip():
        raise ValueError('请明确核实范围')
    review(c,int(form['evidence_id']),form['decision'],str(actor[0]),str(form['reason'])[:300],
           form.get('scope','').strip())
