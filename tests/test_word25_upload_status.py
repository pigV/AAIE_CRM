"""Confirmed Word cases use real Review persistence and canonical projections."""
import io
import unittest
from tests import test_business_change_school_chain as fixture
import app


class Word25UploadStatusTests(unittest.TestCase):
    def setUp(self):
        self.f=fixture.SchoolMaterialChainTests();self.f.setUp();self.addCleanup(self.f.doCleanups)
        self.db=self.f.db;self.h=self.f.h;self.sid=self.f.sid;self.cycle=self.f.cycle

    def test_new_higher_education_offer_is_bound_to_current_cycle_and_advances(self):
        self.db.execute("UPDATE students SET application_stream='higher_education' WHERE student_id=?",(self.sid,))
        self.db.execute("UPDATE application_cycles SET education_stream='higher_education' WHERE id=?",(self.cycle,))
        self.f.review('Offer','Offer',{'school_name':'Synthetic University'})
        row=self.db.one('SELECT application_cycle_id FROM offers WHERE student_id=?',(self.sid,))
        self.assertEqual(self.cycle,row[0])
        self.assertEqual('08_offer_acceptance',self.f.stage())

    def coe_chain(self,given='Match',family='Student',can_select=True,signed_kind='SignedOffer',before_coe=None,identity=True):
        from reportlab.pdfgen import canvas
        self.db.execute("UPDATE students SET passport_first_name='Match',passport_last_name='Student' WHERE student_id=?",(self.sid,))
        city=self.db.execute("INSERT INTO school_cities(city_name,state) VALUES('Word25 City','VIC')")
        school='Synthetic Word25 School'
        self.db.execute("INSERT INTO schools(school_name,city_id,sector_key,school_type,state,created_at,updated_at) VALUES(?,?,'public','Secondary','VIC',?,?)",(school,city,self.f.stamp,self.f.stamp))
        self.f.review('Offer',signed_kind,{'school_name':school},extra={'extract_offer_date_0':'2026-11-01','extract_offer_expiry_date_0':'2027-12-31'})
        if before_coe:before_coe()
        protected=[r[0] for r in self.db.all("SELECT name FROM sqlite_master WHERE type='table' AND (name LIKE 'revenue_%' OR name IN ('payments','contracts'))")]
        before={t:tuple(tuple(r) for r in self.db.all('SELECT * FROM '+t+' ORDER BY rowid')) for t in protected}
        out=io.BytesIO();pdf=canvas.Canvas(out)
        for i,text in enumerate(['Overseas Student Confirmation-of-Enrolment (CoE)','B. COURSE DETAILS','Provider: Department of Education [00861K]','Course: Secondary (7-12) [019048F]','Course Start Date: 27/01/2027','Course End Date: 20/12/2030','C. STUDENT DETAILS','Family Name: '+family,'Given Names: '+given,'D. NOTES']):pdf.drawString(30,790-24*i,text)
        pdf.save();data=out.getvalue() if identity else self.f.pdf('SYNTHETIC COE - no readable identity')
        token=app.create_upload_review(self.sid,'COE + OSHC',[app.Upload('files','synthetic-coe.pdf','application/pdf',data)],self.f.actor,{'document_kind':'COE'})
        self.h.form={'csrf':'synthetic','confirm_item_0':'1','document_type_0':'COE','intake_defer_0':'1','extract_coe_provider_0':'Department of Education [00861K]','extract_coe_course_0':'Secondary (7-12) [019048F]','extract_coe_start_date_0':'2027-01-27','extract_coe_end_date_0':'2030-12-20'}
        if can_select:
            result=self.h.upload_review_confirm('POST',self.sid,token)
        else:
            from unittest.mock import patch
            with patch.object(app,'can_workflow_module_save',side_effect=lambda user,module:module!='Offer'):
                result=self.h.upload_review_confirm('POST',self.sid,token)
        self.assertEqual('success',result[2],result)
        for table,rows in before.items():self.assertEqual(rows,tuple(tuple(r) for r in self.db.all('SELECT * FROM '+table+' ORDER BY rowid')),table)
        return token

    def confirm_uploaded_coe(self):
        from final_school_coe import historical_school_coe_rows

        self.f.assert_coe_stage('09_waiting_coe', '待确认最终学校及 CoE')
        self.assertEqual(0, self.db.one('SELECT count(*) FROM final_school_coe_confirmations')[0])
        with self.db.read_snapshot() as conn:
            row, = historical_school_coe_rows(conn, self.sid)
        self.h.form = {'offer_event_id': str(row['offer_event_id']), 'evidence_reviewed': 'yes'}
        self.assertEqual('success', self.h.student_coe_confirm_final_school('POST', self.sid, row['coe_id'])[2])

    def test_explicitly_confirmed_coe_advances_without_inventing_payment(self):
        self.coe_chain()
        self.confirm_uploaded_coe()
        self.f.assert_coe_stage('10_visa_submission', 'CoE 已确认 · 等待递交 Visa')
        self.assertEqual(1,self.db.one('SELECT count(*) FROM final_school_coe_confirmations')[0])
        self.assertIsNone(self.db.one('SELECT payment_completed_at FROM cycle_final_acceptances')[0])

    def test_batch_confirms_earlier_language_and_main_coe_with_separate_evidence(self):
        from final_school_coe import current_school_coe_rows, school_coe_batch_rows
        from revenue.claim_eligibility import ClaimEligibilityResolver

        self.coe_chain()
        language_doc = self.f.review(
            'COE + OSHC', 'COE', {},
            {'intake_defer_0': '1', 'extract_coe_provider_0': 'Synthetic Private Language School',
             'extract_coe_course_0': 'English Language (ELICOS)',
             'extract_coe_start_date_0': '2027-01-10', 'extract_coe_end_date_0': '2030-12-19'},
        )
        with self.db.read_snapshot() as conn:
            rows = school_coe_batch_rows(conn, self.sid, self.cycle, allow_historical=True)
            self.assertEqual([], school_coe_batch_rows(conn, 'OTHER', self.cycle, allow_historical=True))
        main, language = rows
        self.assertEqual(['main', 'language'], [row['course_kind'] for row in rows])
        html = self.h.coe_final_school_review(self.sid)
        self.assertEqual(1, html.count('type="submit"'))
        self.assertEqual(2, html.count('type="checkbox"'))
        self.assertIn('27/01/2027', html)
        self.assertIn('10/01/2027', html)
        self.assertNotIn('2027-01-27', html)

        self.h.form = {'cycle_id': str(self.cycle), 'coe_choice': [main['choice'], 'language/0']}
        self.assertEqual('error', self.h.student_coe_confirm_final_schools('POST', self.sid)[2])
        self.assertEqual(0, self.db.one('SELECT count(*) FROM final_school_coe_confirmations')[0])

        self.h.form['coe_choice'] = [language['choice'], main['choice']]
        from unittest.mock import patch

        with patch('final_school_coe.confirm_language_coe', side_effect=ValueError('synthetic stale language')):
            self.assertEqual('error', self.h.student_coe_confirm_final_schools('POST', self.sid)[2])
        self.assertEqual(0, self.db.one('SELECT count(*) FROM final_school_coe_confirmations')[0])
        self.assertEqual(0, self.db.one('SELECT count(*) FROM cycle_final_acceptances')[0])

        self.assertEqual('success', self.h.student_coe_confirm_final_schools('POST', self.sid)[2])
        self.assertEqual('success', self.h.student_coe_confirm_final_schools('POST', self.sid)[2])
        self.assertEqual(2, self.db.one('SELECT count(*) FROM final_school_coe_confirmations')[0])
        self.assertEqual('', self.h.coe_final_school_review(self.sid))
        self.f.assert_coe_stage('10_visa_submission', 'CoE 已确认 · 等待递交 Visa')
        with self.db.read_snapshot() as conn:
            main_rows = current_school_coe_rows(conn, (self.cycle,))
            self.assertEqual([main['coe_id']], [row['coe_id'] for row in main_rows])
            resolver = ClaimEligibilityResolver(conn)
            line = {'application_cycle_id': self.cycle, 'student_id': self.sid,
                    'final_acceptance_id': main_rows[0]['acceptance_id']}
            self.assertEqual(
                (True, main['file_path']),
                resolver._current_coe_path({**line, 'component_source_kind': 'final_acceptance'}),
            )
            self.assertEqual(
                (True, language_doc['file_path']),
                resolver._current_coe_path({**line, 'component_source_kind': 'school_language_course',
                                            'coe_oshc_id': language['coe_id']}),
            )

    def test_closure_note_is_visible_in_followup_even_after_student_starts_a_new_round(self):
        from application_cycle import create_student_cycle
        from cycle_closure import staff_close_application

        with self.db.transaction() as conn:
            staff_close_application(conn, self.cycle, self.sid, 'family_abandoned', 1, self.f.stamp,
                                    note='Synthetic closure <original note>')
            create_student_cycle(conn, self.sid, 'initial', self.f.stamp, 1)
        student = self.db.one('SELECT * FROM students WHERE student_id=?', (self.sid,))
        html = self.h.student_detail_tab_content(student, 'reminders')
        self.assertIn('aria-label="结案备注"', html)
        self.assertEqual(1, html.count('Synthetic closure &lt;original note&gt;'))
        self.assertIn('失败结案 · 家长放弃', html)
        self.assertNotIn('Synthetic closure <original note>', html)
        self.assertEqual(0, self.db.one(
            "SELECT count(*) FROM reminders WHERE source_type='student_followup_note' AND student_id=?", (self.sid,)
        )[0])

    def test_wrong_student_coe_never_advances_or_creates_acceptance(self):
        self.coe_chain(given='Someone',family='Else')
        self.assertNotEqual('10_visa_submission',self.f.stage())
        self.assertEqual(0,self.db.one('SELECT count(*) FROM final_school_coe_confirmations')[0])
        self.assertEqual(0,self.db.one('SELECT count(*) FROM cycle_final_acceptances')[0])

    def test_coe_only_permission_saves_material_without_selecting_final_offer(self):
        self.coe_chain(can_select=False)
        self.assertNotEqual('10_visa_submission',self.f.stage())
        self.assertEqual(0,self.db.one('SELECT count(*) FROM cycle_final_acceptances')[0])
        self.assertEqual(1,self.db.one('SELECT count(*) FROM coe_oshc')[0])

    def test_offer_acceptance_document_and_matching_coe_complete_the_same_chain(self):
        self.coe_chain(signed_kind='OfferAcceptance')
        self.confirm_uploaded_coe()
        self.f.assert_coe_stage('10_visa_submission', 'CoE 已确认 · 等待递交 Visa')
        self.assertEqual(1,self.db.one('SELECT count(*) FROM final_school_coe_confirmations')[0])

    def test_two_signed_offers_require_explicit_final_selection(self):
        self.coe_chain(before_coe=lambda:self.f.review('Offer','SignedOffer',{'school_name':'Synthetic Word25 School'}))
        self.assertEqual(0,self.db.one('SELECT count(*) FROM cycle_final_acceptances')[0])

    def test_expired_offer_stays_in_followups_until_its_cycle_closes(self):
        from application_cycle import close_cycle
        from dashboard_confirmed_stages import load_offer_followups

        self.f.review('Offer', 'Offer', {'school_name': 'Synthetic University'})
        offer_id = self.db.one('SELECT id FROM offers WHERE student_id=?', (self.sid,))[0]
        self.db.execute(
            "UPDATE offers SET offer_status='expired',offer_expiry_date='2000-01-01' WHERE id=?", (offer_id,),
        )
        with self.db.read_snapshot() as conn:
            self.assertEqual([offer_id], [row['id'] for row in load_offer_followups(conn)])
        with self.db.transaction() as conn:
            close_cycle(conn, self.cycle, 'withdrawn', self.f.stamp, self.f.actor['id'])
        with self.db.read_snapshot() as conn:
            self.assertEqual([], load_offer_followups(conn))

    def test_same_school_offer_receipts_show_one_deterministic_coe_confirmation(self):
        from dashboard_confirmed_stages import load_offer_followups
        from final_school_coe import historical_school_coe_rows

        def extra_receipts():
            for course_start in ('2027-01-27', '2028-01-27'):
                self.f.review('Offer', 'Offer', {'school_name': 'Synthetic Word25 School'},
                              extra={'extract_course_start_date_0': course_start})

        self.coe_chain(before_coe=extra_receipts, can_select=False)
        offer_events = self.db.all('SELECT id,legacy_offer_id FROM offer_received_events ORDER BY id')
        self.assertEqual(3, len(offer_events))
        self.db.execute("UPDATE offers SET offer_expiry_date='2000-01-01' WHERE student_id=?", (self.sid,))
        with self.db.read_snapshot() as conn:
            rows = historical_school_coe_rows(conn, self.sid)
            self.assertEqual(1, len(rows))
            self.assertEqual(tuple(event['legacy_offer_id'] for event in offer_events[:2]), rows[0]['legacy_offer_ids'])
            self.assertEqual(offer_events[0]['id'], rows[0]['offer_event_id'])
            self.assertEqual([offer_events[-1]['legacy_offer_id']], [row['id'] for row in load_offer_followups(conn)])
        self.f.assert_coe_stage('09_waiting_coe', '待确认最终学校及 CoE')
        review_html = self.h.coe_final_school_review(self.sid)
        self.assertEqual(1, review_html.count('>确认所选 CoE</button>'))
        self.assertEqual(1, review_html.count('name="coe_choice"'))
        choice = f"main/{rows[0]['coe_id']}/{rows[0]['offer_event_id']}"
        self.h.form = {'cycle_id': str(self.cycle), 'coe_choice': choice}
        self.assertEqual('success', self.h.student_coe_confirm_final_schools('POST', self.sid)[2])
        self.assertEqual(1, self.db.one('SELECT count(*) FROM final_school_coe_confirmations')[0])
        self.f.assert_coe_stage('10_visa_submission', 'CoE 已确认 · 等待递交 Visa')
        with self.db.read_snapshot() as conn:
            self.assertEqual([offer_events[-1]['legacy_offer_id']], [row['id'] for row in load_offer_followups(conn)])

    def test_other_school_and_explicitly_different_offer_course_are_not_merged(self):
        from final_school_coe import historical_school_coe_rows, school_coe_review_candidates

        def extra_offers():
            city = self.db.one("SELECT id FROM school_cities WHERE city_name='Word25 City'")[0]
            self.db.execute("""INSERT INTO schools(school_name,city_id,sector_key,school_type,state,created_at,updated_at)
                VALUES('Synthetic Second School',?,'public','Secondary','VIC',?,?)""",
                (city, self.f.stamp, self.f.stamp))
            self.f.review('Offer', 'Offer', {'school_name': 'Synthetic Second School'})
            self.f.review('Offer', 'Offer', {'school_name': 'Synthetic Word25 School'})
            self.db.execute("UPDATE offers SET course_start_date='2028-01-01' WHERE id=(SELECT max(id) FROM offers)")

        self.coe_chain(before_coe=extra_offers, can_select=False)
        with self.db.read_snapshot() as conn:
            rows = historical_school_coe_rows(conn, self.sid)
            self.assertEqual(2, len(rows))
            self.assertEqual(2, len({row['school_id'] for row in rows}))
            self.assertTrue(all(len(row['legacy_offer_ids']) == 1 for row in rows))
            self.assertFalse(school_coe_review_candidates(conn, (self.cycle,), unambiguous_only=True))
        self.f.assert_coe_stage('08_offer_acceptance', '已有 CoE，待核对学校及课程')
        self.db.execute("UPDATE student_documents SET is_active=0 WHERE student_id=? AND document_type='COE'", (self.sid,))
        self.f.assert_coe_stage('08_offer_acceptance', '等待家长接受 Offer')

    def test_expired_offer_or_inactive_signed_attachment_never_auto_selects(self):
        self.coe_chain(before_coe=lambda:self.db.execute("UPDATE offers SET offer_expiry_date='2000-01-01' WHERE student_id=?",(self.sid,)))
        self.assertEqual(0,self.db.one('SELECT count(*) FROM cycle_final_acceptances')[0])

    def test_unreadable_identity_is_retained_for_staff_review_without_advancing(self):
        self.coe_chain(identity=False)
        self.assertEqual(0,self.db.one('SELECT count(*) FROM cycle_final_acceptances')[0])
        self.assertEqual(1,self.db.one('SELECT count(*) FROM coe_oshc')[0])

    def test_repeat_coe_confirmation_and_withdrawn_acceptance_do_not_create_or_restore_selection(self):
        from reviewed_upload_workflow import prepare_coe_identity,confirm_matching_school_coe
        from workflow_offer_events import withdraw_final_acceptance
        from pathlib import Path
        self.coe_chain()
        coe=self.db.one('SELECT id,file_path FROM coe_oshc')
        identity=prepare_coe_identity(Path(coe['file_path']).read_bytes())
        with self.db.transaction() as c:
            self.assertTrue(confirm_matching_school_coe(c,self.sid,coe['id'],identity,self.f.actor,self.f.stamp,can_select_offer=True))
        self.assertEqual(1,self.db.one('SELECT count(*) FROM cycle_final_acceptances')[0])
        with self.db.transaction() as c:
            withdraw_final_acceptance(c,self.cycle,occurred_at=self.f.stamp,actor_user_id=self.f.actor['id'],reason='synthetic withdrawal')
            self.assertFalse(confirm_matching_school_coe(c,self.sid,coe['id'],identity,self.f.actor,self.f.stamp,can_select_offer=True))
        self.assertEqual(0,self.db.one("SELECT count(*) FROM cycle_final_acceptances WHERE acceptance_status='active'")[0])
        self.assertEqual(1,self.db.one('SELECT count(*) FROM cycle_final_acceptances')[0])

    def test_explicit_cycle_selection_survives_real_upload_review_request(self):
        row=dict(self.db.one('SELECT * FROM application_cycles WHERE id=?',(self.cycle,)))
        row.pop('id');row['cycle_uid']='word25-second';row['sequence_no']+=1;row['education_stream']='higher_education'
        second=self.db.execute('INSERT INTO application_cycles('+','.join(row)+') VALUES('+','.join('?' for _ in row)+')',tuple(row.values()))
        self.f.review('Offer','Offer',{'school_name':'Synthetic University'},extra={'offer_application_cycle_id':str(second)})
        self.assertEqual(second,self.db.one('SELECT application_cycle_id FROM offers')[0])

    def test_invalid_posted_cycle_rolls_back_review_material_and_offer(self):
        token=app.create_upload_review(self.sid,'Offer',[app.Upload('files','synthetic-offer.pdf','application/pdf',self.f.pdf('SYNTHETIC ONLY'))],self.f.actor,{'school_name':'Synthetic University'})
        self.h.form={'csrf':'synthetic','confirm_item_0':'1','document_type_0':'Offer','offer_application_cycle_id':'999999'}
        result=self.h.upload_review_confirm('POST',self.sid,token)
        self.assertEqual('error',result[2])
        self.assertEqual(0,self.db.one('SELECT count(*) FROM offers')[0])
        self.assertEqual(0,self.db.one('SELECT count(*) FROM student_documents')[0])

    def test_inactive_signed_document_is_not_acceptance_evidence(self):
        self.coe_chain(before_coe=lambda:self.db.execute("UPDATE student_documents SET is_active=0 WHERE student_id=? AND document_type='SignedOffer'",(self.sid,)))
        self.assertEqual(0,self.db.one('SELECT count(*) FROM cycle_final_acceptances')[0])

    def test_withdrawn_offer_event_never_auto_creates_final_selection(self):
        from offer_acceptance import ensure_canonical_offer_event
        from workflow_offer_events import record_offer_state
        def withdraw():
            oid=self.db.one('SELECT id FROM offers')[0]
            with self.db.transaction() as c:
                event=ensure_canonical_offer_event(c,oid,self.f.actor)
                record_offer_state(c,event,state='withdrawn',occurred_at=self.f.stamp,actor_user_id=self.f.actor['id'],reason='synthetic invalidated receipt')
        self.coe_chain(before_coe=withdraw)
        self.assertEqual(0,self.db.one('SELECT count(*) FROM cycle_final_acceptances')[0])

    def test_ordinary_review_cannot_silently_rebind_explicit_progression_to_initial(self):
        row=dict(self.db.one('SELECT * FROM application_cycles WHERE id=?',(self.cycle,)))
        row.pop('id');row['cycle_uid']='word25-progression';row['sequence_no']+=1;row['education_stream']='higher_education';row['cycle_type']='progression'
        row['source_student_case_id']=self.db.execute("INSERT INTO student_cases(student_id,case_type,sequence_no,status,active_slot,created_by,created_at,updated_by,updated_at) VALUES(?,'progression',1,'in_progress',1,?,?,?,?)",(self.sid,self.f.actor['id'],self.f.stamp,self.f.actor['id'],self.f.stamp))
        second=self.db.execute('INSERT INTO application_cycles('+','.join(row)+') VALUES('+','.join('?' for _ in row)+')',tuple(row.values()))
        city=self.db.execute("INSERT INTO school_cities(city_name,state) VALUES('Select City','VIC')")
        self.db.execute("INSERT INTO schools(school_name,city_id,sector_key,school_type,state,created_at,updated_at) VALUES('Synthetic Selection School',?,'public','Secondary','VIC',?,?)",(city,self.f.stamp,self.f.stamp))
        token=app.create_upload_review(self.sid,'Offer',[app.Upload('files','synthetic-offer.pdf','application/pdf',self.f.pdf('SYNTHETIC ONLY'))],self.f.actor,{'school_name':'Synthetic Selection School'})
        self.h.form={'csrf':'synthetic','confirm_item_0':'1','document_type_0':'Offer','offer_application_cycle_id':str(second)}
        result=self.h.upload_review_confirm('POST',self.sid,token)
        self.assertEqual('error',result[2])
        self.assertEqual(0,self.db.one('SELECT count(*) FROM offers')[0])
        self.assertEqual(0,self.db.one('SELECT count(*) FROM student_documents')[0])
