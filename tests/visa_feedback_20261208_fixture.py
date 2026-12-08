"""Task-only acceptance fixtures with original PDF bytes and synthetic identities."""
from pathlib import Path
import hashlib
import json


def seed(app):
    import staging_environment
    from business_changes.schema import install
    import visa_documents_candidate as docs
    from pypdf import PdfReader
    active=staging_environment.ACTIVE
    assert active and active.root==Path(__file__).parents[1]/'STAGING_DATA'
    stamp=app.now_iso()
    import re
    with app.db.transaction() as c:
        if not c.execute("SELECT 1 FROM sqlite_master WHERE name='student_cases'").fetchone():
            sql=(Path(__file__).parents[1]/'migrations/20260728_001_student_case_phase1.sql').read_text()
            c.execute(re.search(r'CREATE TABLE student_cases \([\s\S]*?\n\);',sql).group())
    with app.db.transaction() as c:
        if not c.execute("SELECT 1 FROM sqlite_master WHERE name='business_change_events'").fetchone():install(c)
        c.execute("INSERT OR REPLACE INTO system_settings(key,value,updated_at) VALUES('business_change_sync_v1','enabled',?)",(stamp,))
    # Adapt only synthetic student folder pointers to their retained original copy.
    for cid in (22,40,54,61):
        row=app.db.one('SELECT file_path FROM visa_case_documents WHERE visa_case_id=? LIMIT 1',(cid,))
        if row:app.db.execute('UPDATE students SET folder_path=? WHERE student_id=?',
            (str(Path(row['file_path']).parent.parent),f'9900{cid}'))
    with app.db.transaction() as c:
        app.db.ensure_columns(c,'visa_checklist_items',{'category':'TEXT','document_type':'TEXT','item_name':'TEXT',
            'requirement_status':'TEXT','item_status':'TEXT','sort_order':'INTEGER'})
    handler=object.__new__(app.CRMHandler);handler.user={'id':1,'username':'admin','role_name':'Admin'}
    for case in app.db.all('SELECT * FROM visa_cases'):
        for item in handler.visa_material_template(case):
            app.db.execute('UPDATE visa_checklist_items SET category=?,document_type=?,item_name=?,requirement_status=? WHERE visa_case_id=? AND item_key=?',
                (item['category'],item['material_name'],item['material_name'],handler.visa_material_required_status_label(item['required_status']),case['id'],item['item_key']))
    if app.db.one('SELECT 1 FROM visa_cases WHERE id=23'):return
    for cid,first,last,cycle in [(22,'Yuxi','FU',50),(40,'Jizhi','YANG',58),(54,'Mingxuan','WANG',33),(61,'Yitian','SUN',39)]:
        if app.db.one('SELECT 1 FROM visa_cases WHERE id=?',(cid,)):continue
        sid=f'9900{cid}';folder=app.nas.create_student_tree(sid,first,last)
        app.db.execute('''INSERT OR IGNORE INTO students(student_id,passport_first_name,passport_last_name,current_status,
            created_date,updated_at,form_data_json,folder_path,nas_status) VALUES(?,?,?,'Active',?,?,'{}',?,'ready')''',
            (sid,first,last,stamp,stamp,str(folder)))
        app.db.execute('''INSERT INTO application_cycles(id,cycle_uid,student_id,cycle_type,sequence_no,status,
            opened_at,created_at,updated_at) VALUES(?,?,?,'initial',1,'active',?,?,?)''',(cycle,f'synthetic-{cycle}',sid,stamp,stamp,stamp))
        app.db.execute('''INSERT INTO visa_cases(id,student_id,application_cycle_id,visa_case_name,visa_type,applicant_name,
            application_type,status,result_status,created_at,updated_at) VALUES(?,?,?,?,?,?,'New Application','Draft','Pending',?,?)''',
            (cid,sid,cycle,f'Synthetic {first} case','500 Student Visa',f'{first} {last}',stamp,stamp))
        original=active.root/'original-files'/f'case-{cid}-grant.pdf';target=Path(folder)/'Visa Management'/original.name
        target.parent.mkdir(parents=True,exist_ok=True);target.write_bytes(original.read_bytes())
        text='\n'.join(page.extract_text() or '' for page in PdfReader(str(target)).pages)
        with app.db.transaction() as c:
            doc=docs.register_document(c,cid,file_path=str(target),original_name=original.name,version=1,
                sha256=hashlib.sha256(target.read_bytes()).hexdigest(),category='grant_letter',actor_user_id=1,occurred_at=stamp)
            extraction=docs.save_extraction(c,cid,doc['id'],text=text,actor_user_id=1,occurred_at=stamp)
            if cid!=22:docs.confirm_letter(c,cid,extraction['id'],values=json.loads(extraction['proposed_json']),actor_user_id=1,occurred_at=stamp)
        handler=object.__new__(app.CRMHandler);handler.user={'id':1,'username':'admin','role_name':'Admin'};handler.csrf='fixture';handler.query={}
        handler.visa_material_initialize_checklist(app.db.one('SELECT * FROM visa_cases WHERE id=?',(cid,)))
    # Reconstruct only the known historical anomaly in this synthetic fixture;
    # restore the production ownership guard before serving any request.
    with app.db.transaction() as c:
        c.execute("INSERT INTO visa_cases(id,student_id,application_cycle_id,visa_case_name,visa_type,created_at,updated_at,status,result_status) VALUES(23,'990022',50,'Synthetic Guardian','590 Guardian Visa',?,?,'Granted','Granted')",(stamp,stamp))
        trigger=c.execute("SELECT sql FROM sqlite_master WHERE type='trigger' AND name='visa_decision_events_ownership_insert'").fetchone()
        if trigger:c.execute('DROP TRIGGER visa_decision_events_ownership_insert')
        record=c.execute("INSERT INTO visas(student_id,file_path,visa_type,visa_sector,visa_grant_date,visa_start_date,visa_expiry_date,visa_conditions,visa_status,created_at) VALUES('990022','/synthetic/historical-guardian.pdf','590','','2026-10-30','','2030-03-15','','granted',?)",(stamp,)).lastrowid
        c.execute("""INSERT INTO visa_decision_events(application_cycle_id,student_id,visa_case_id,decision_type,
            decision_date,confirmed_at,decision_source,idempotency_key,recorded_by_user_id,created_at,visa_record_id)
            VALUES(50,'990022',23,'grant','2026-10-30',?,'visa_record','synthetic-old-guardian',1,?,?)""",(stamp,stamp,record))
        if trigger:c.execute(trigger[0])
        c.execute("UPDATE application_cycles SET status='closed',outcome='granted',closed_at=? WHERE id=50",(stamp,))


def seed_finance(app):
    """Initialize empty task-owned Revenue authority, never production data."""
    from revenue.repository import RevenueRepository
    from revenue.client_fee_rules import FeeRuleAuthorityService
    from revenue.parent_guardian_intake import record_submitted_parent_guardian_intake
    stamp=app.now_iso();root=Path(__file__).parents[1]
    if app.db.one("SELECT 1 FROM parent_form_tokens WHERE token='synthetic-guardian-intake'"):return
    for table,name in [('revenue_module_state','20260829_032_revenue_commission_v1.sql'),
                       ('revenue_payment_receipts','20260901_034_revenue_client_payment_receipt.sql')]:
        if not app.db.one('SELECT 1 FROM sqlite_master WHERE name=?',(table,)):
            with app.db.transaction() as c:c.executescript((root/'migrations'/name).read_text())
    with app.db.transaction() as c:
        app.db.ensure_columns(c,'parent_form_tokens',{'intake_type':"TEXT DEFAULT 'ordinary_new_application'"})
        app.db.ensure_columns(c,'contracts',{'application_cycle_id':'INTEGER','contract_date':'TEXT'})
        c.execute("UPDATE revenue_module_state SET status='active',cutover_at='2026-01-01',activated_by=1 WHERE id=1")
        FeeRuleAuthorityService(RevenueRepository(c)).initialize_2026(actor_user_id=1,actor_role='Admin',idempotency_key='synthetic-visa-rule-seed')
        c.execute("INSERT INTO parent_form_tokens(token,student_id,created_by,created_at,expires_at,submitted_at,intake_type) VALUES('synthetic-guardian-intake','990002',1,?,'2027-12-31',?,'ordinary_new_application')",(stamp,stamp))
        c.execute("INSERT INTO application_cycles(id,cycle_uid,student_id,parent_form_token,cycle_type,sequence_no,status,opened_at,created_at,updated_at) VALUES(901,'synthetic-guardian-cycle','990002','synthetic-guardian-intake','initial',1,'active',?,?,?)",(stamp,stamp,stamp))
        c.execute("INSERT INTO parents(student_id,parent_type,passport_first_name,passport_last_name) VALUES('990002','father','Parent','Father')")
        form={'requires_parent_accompaniment':'是','accompanying_person_relationship':'父亲',
              'father_passport_first_name':'Parent','father_passport_last_name':'Father'}
        c.execute("UPDATE students SET form_data_json=? WHERE student_id='990002'",(json.dumps(form),))
        before=c.execute('SELECT count(*) FROM visa_cases').fetchone()[0]
        result=record_submitted_parent_guardian_intake(c,'990002','synthetic-guardian-intake',occurred_at=stamp)
        assert result and result['aggregate_uid'].startswith('fee-item'),result
        assert before==c.execute('SELECT count(*) FROM visa_cases').fetchone()[0]
