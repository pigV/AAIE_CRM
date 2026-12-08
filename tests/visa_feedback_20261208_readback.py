"""Final real-handler readback and multi-page Word acceptance in the task runtime."""
from pathlib import Path
import hashlib,json,re,sqlite3
from http.cookiejar import CookieJar
from urllib.request import build_opener,HTTPCookieProcessor,Request
from urllib.parse import urlencode
ROOT=Path(__file__).parents[1];BASE='http://127.0.0.1:19368'
op=build_opener(HTTPCookieProcessor(CookieJar()))
def fetch(path,data=None,headers=None):
 with op.open(Request(BASE+path,data=data,headers=headers or {}),timeout=30) as r:return r.read(),dict(r.headers)
def csrf(html):return re.search(r'name="csrf" value="([^"]+)"',html)[1]
fetch('/login',urlencode({'username':'admin','password':'DemoResult!2026'}).encode())
c=sqlite3.connect((ROOT/'STAGING_DATA/database/staging.db').as_uri()+'?mode=ro',uri=True);c.row_factory=sqlite3.Row;c.execute('PRAGMA query_only=ON')
checks=[]
for f in json.loads((ROOT/'STAGING_DATA/original-files/manifest.json').read_text()):
 name=Path(f['file']).name;row=c.execute('SELECT * FROM visa_case_documents WHERE visa_case_id=62 AND original_name=?',(name,)).fetchone();assert row
 data,_=fetch(f'/visa-management/cases/62/documents/{row["id"]}/file?download=1')
 assert hashlib.sha256(data).hexdigest()==f['sha256'];checks.append(f['kind']+' original upload-confirm-byte-readback');print('PASS',checks[-1])
from docx import Document
path=ROOT/'STAGING_DATA/original-files/Salary Word preview long document.docx'
doc=Document()
for i in range(100):doc.add_paragraph(f'Synthetic Salary preview line {i+1}')
doc.save(path)
html,_=fetch('/visa-management/cases/62/applicant/material-batch-upload');token=csrf(html.decode())
row=c.execute('SELECT * FROM visa_case_documents WHERE visa_case_id=62 AND original_name=?',(path.name,)).fetchone()
if not row:
 boundary='----VisaAcceptance20261208'
 parts=[f'--{boundary}\r\nContent-Disposition: form-data; name="csrf"\r\n\r\n{token}\r\n'.encode(),
        f'--{boundary}\r\nContent-Disposition: form-data; name="files"; filename="{path.name}"\r\nContent-Type: application/vnd.openxmlformats-officedocument.wordprocessingml.document\r\n\r\n'.encode(),path.read_bytes(),f'\r\n--{boundary}--\r\n'.encode()]
 html,_=fetch('/visa-management/cases/62/applicant/material-batch-upload',b''.join(parts),{'Content-Type':f'multipart/form-data; boundary={boundary}'})
 html=html.decode();pending=c.execute('SELECT id FROM visa_only_material_uploads WHERE visa_case_id=62 AND original_name=?',(path.name,)).fetchone()[0]
 item=c.execute("SELECT id FROM visa_checklist_items WHERE visa_case_id=62 AND title='Salary'").fetchone()[0]
 data={'csrf':csrf(html),'document_ids':pending,f'final_item_{pending}':item,'return_tab':'material_checklist'}
 fetch('/visa-management/cases/62/applicant/material-batch-upload/confirm',urlencode(data).encode())
 row=c.execute('SELECT * FROM visa_case_documents WHERE visa_case_id=62 AND original_name=?',(path.name,)).fetchone();assert row
first,h1=fetch(f'/visa-management/cases/62/documents/{row["id"]}/preview?page=1');second,h2=fetch(f'/visa-management/cases/62/documents/{row["id"]}/preview?page=2')
assert h2.get('X-Preview-Page')=='2',h2
assert int(h2.get('X-Preview-Page-Count','0'))>=2,h2
assert first.startswith(b'\x89PNG') and second.startswith(b'\x89PNG') and first!=second
checks.append('real Word upload-confirm-page2 distinct PNG');print('PASS',checks[-1])
html,_=fetch('/visa-management/cases/62/workspace?visa_tab=material_checklist');html=html.decode();assert '/students//visa-cases/62' not in html
checks.append('independent full page canonical tabs');print('PASS',checks[-1])
html,_=fetch('/api/business-changes/snapshot?surface=visa_case_workspace&case_id=62');assert b'/students//visa-cases/62' not in html
checks.append('independent snapshot canonical tabs');print('PASS',checks[-1])
(ROOT/'STAGING_DATA/logs/readback-acceptance.json').write_text(json.dumps({'passed':checks},ensure_ascii=False,indent=2))
