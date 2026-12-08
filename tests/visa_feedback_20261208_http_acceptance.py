"""Drive real HTTP handlers and verify task-only DB/files, not a browser substitute."""
from pathlib import Path
import hashlib,json,re,sqlite3
from http.cookiejar import CookieJar
from urllib.request import build_opener,HTTPCookieProcessor,Request
from urllib.parse import urlencode,urlsplit
from urllib.error import HTTPError
ROOT=Path(__file__).parents[1];BASE='http://127.0.0.1:19368'
assert json.loads((ROOT/'STAGING_DATA/staging.json').read_text())['root']==str(ROOT/'STAGING_DATA')
op=build_opener(HTTPCookieProcessor(CookieJar()));checks=[]
def get(path):
 with op.open(BASE+path,timeout=30) as r:return r.read().decode(),r.url

def post(path,data):
 with op.open(Request(BASE+path,data=urlencode(data).encode()),timeout=30) as r:return r.read().decode(),r.url

def csrf(html):return re.search(r'name="csrf" value="([^"]+)"',html)[1]
def check(label,condition):
 assert condition,label
 checks.append(label);print('PASS',label,flush=True)
def db():
 c=sqlite3.connect((ROOT/'STAGING_DATA/database/staging.db').as_uri()+'?mode=ro',uri=True);c.row_factory=sqlite3.Row;c.execute('PRAGMA query_only=ON');return c

html,_=get('/login');html,_=post('/login',{'username':'admin','password':'DemoResult!2026'})
check('real login', 'System Admin' in html)
html,_=get('/visa-management');check('merged overview columns','<th>签证类型</th><th>办理进度</th><th>签证结果</th>' in html and '<th>Subclass</th>' not in html)
with db() as c:
 for case_id in (22,40,54,61):
  row=c.execute('SELECT id,file_path FROM visa_case_documents WHERE visa_case_id=? LIMIT 1',(case_id,)).fetchone()
  with op.open(BASE+f'/visa-management/cases/{case_id}/documents/{row["id"]}/file?download=1') as r:data=r.read()
  check(f'original case {case_id} exact HTTP readback',hashlib.sha256(data).digest()==hashlib.sha256((ROOT/'STAGING_DATA/original-files'/f'case-{case_id}-grant.pdf').read_bytes()).digest())
  if case_id==22:
   check('Yuxi case Granted',c.execute('SELECT result_status FROM visa_cases WHERE id=22').fetchone()[0]=='Granted')
   event=c.execute('SELECT visa_case_id FROM visa_decision_events WHERE application_cycle_id=50').fetchone()
   check('legacy Guardian event preserved',event[0]==23)
   x=c.execute('SELECT * FROM visa_letter_extractions WHERE visa_case_id=22 ORDER BY id DESC LIMIT 1').fetchone()
   before=c.execute('SELECT count(*) FROM visa_case_confirmed_decisions WHERE visa_case_id=22').fetchone()[0]
   values=json.loads(x['proposed_json']);page,_=get('/visa-management/cases/22/workspace')
   page,_=post('/visa-management/cases/22/workspace',dict(values,action='confirm',extraction_id=x['id'],csrf=csrf(page),return_result_ui='1'))
   check('confirmation replay one retained decision',before==c.execute('SELECT count(*) FROM visa_case_confirmed_decisions WHERE visa_case_id=22').fetchone()[0])
 page,_=get('/visa-management/cases/62/workspace?visa_tab=material_checklist')
 check('independent edited name persisted','Original grant acceptance copy.pdf' in page)
 row=c.execute('SELECT * FROM visa_case_documents WHERE visa_case_id=62 ORDER BY id LIMIT 1').fetchone()
 with op.open(BASE+f'/visa-management/cases/62/documents/{row["id"]}/file?download=1') as r:
  check('independent attachment exact download',hashlib.sha256(r.read()).hexdigest()==row['sha256']);check('download attachment header','attachment' in r.headers['Content-Disposition'])
 try:op.open(BASE+f'/visa-management/cases/61/documents/{row["id"]}/preview')
 except HTTPError as e:check('cross-case preview rejected',e.code==404)
 else:raise AssertionError('cross-case preview allowed')
 before_fee=[tuple(r) for r in c.execute("SELECT uid,net_cents,status FROM revenue_fee_items WHERE student_id='990002'")]
 check('intake has single A$900 fee and no 590 case',len(before_fee)==1 and before_fee[0][1]==90000 and c.execute("SELECT count(*) FROM visa_cases WHERE student_id='990002' AND visa_type='590 Guardian Visa'").fetchone()[0]==0)
 html,_=get('/students/990002/visa-cases/new?family=590');token=csrf(html)
 data={'csrf':token,'visa_type':'590 Guardian Visa','application_type':'New Application','main_applicant':'Parent Father','status':'Draft','application_cycle_id':'901','applicant_count':'1','result_status':'Pending','guardian_applicant':''}
 html,url=post('/students/990002/visa-cases/new',data)
 check('590 without explicit confirmation blocked','明确确认' in html and c.execute("SELECT count(*) FROM visa_cases WHERE student_id='990002' AND visa_type='590 Guardian Visa'").fetchone()[0]==0)
 html,url=post('/students/990002/visa-cases/new',dict(data,confirm_guardian_case='1'))
 found=re.search(r'/visa-cases/(\d+)',urlsplit(url).path);check('staff confirmed 590 created',bool(found))
 case_id=int(found[1]);check('590 binds same A$900 receivable',before_fee==[tuple(r) for r in c.execute("SELECT uid,net_cents,status FROM revenue_fee_items WHERE student_id='990002'")])
 check('no payment manufactured',c.execute('SELECT count(*) FROM revenue_payments').fetchone()[0]==0)
 check('binding receipt references staff case',c.execute("SELECT json_extract(result_json,'$.visa_case_id') FROM revenue_idempotency_receipts WHERE idempotency_key='parent-guardian-fee-binding:901'").fetchone()[0]==case_id)
 token=csrf(html)
 try:post(f'/visa-management/cases/{case_id}/archive',{'csrf':'invalid','confirm_archive':'1','reason':'Synthetic CSRF test'})
 except HTTPError as e:check('archive CSRF protected',e.code==403)
 else:raise AssertionError('archive accepted invalid CSRF')
 html,url=post(f'/visa-management/cases/{case_id}/archive',{'csrf':token,'confirm_archive':'1','reason':'Synthetic unneeded draft acceptance'})
 check('soft delete redirects to list',urlsplit(url).path=='/visa-management')
 check('case archived and fee retained',c.execute('SELECT archived_at FROM visa_cases WHERE id=?',(case_id,)).fetchone()[0] and before_fee==[tuple(r) for r in c.execute("SELECT uid,net_cents,status FROM revenue_fee_items WHERE student_id='990002'")])
 post(f'/visa-management/cases/{case_id}/archive',{'csrf':token,'confirm_archive':'1','reason':'Synthetic replay'})
 check('archive retry one audit',c.execute("SELECT count(*) FROM visa_document_audit WHERE visa_case_id=? AND action='case_archived'",(case_id,)).fetchone()[0]==1)
(ROOT/'STAGING_DATA/logs/http-acceptance.json').write_text(json.dumps({'passed':checks,'count':len(checks)},ensure_ascii=False,indent=2))
print('PASS TOTAL',len(checks),flush=True)
