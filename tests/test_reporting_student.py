import sqlite3
import unittest

from reporting_student import education_stages, load_student_metrics


class StudentReportingTest(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(':memory:')
        self.addCleanup(self.conn.close)
        self.conn.executescript("""
            CREATE TABLE application_cycles (
                id INTEGER PRIMARY KEY, student_id TEXT, cycle_type TEXT,
                education_stream TEXT, parent_form_token TEXT, opened_at TEXT
            );
            CREATE TABLE student_change_logs (
                id INTEGER PRIMARY KEY, student_id TEXT, field_name TEXT,
                old_value TEXT, new_value TEXT, changed_at TEXT
            );
            CREATE TABLE coe_oshc (
                id INTEGER PRIMARY KEY, student_id TEXT, application_cycle_id INTEGER,
                document_kind TEXT, school_name TEXT, coe_provider TEXT, coe_course TEXT,
                coe_course_level TEXT, file_path TEXT, coe_start_date TEXT, created_at TEXT,
                superseded_by_coe_id INTEGER
            );
            CREATE TABLE transfer_coe_confirmations (
                id INTEGER PRIMARY KEY, application_cycle_id INTEGER, coe_oshc_id INTEGER,
                issued_date TEXT, status TEXT
            );
            CREATE TABLE higher_education_providers (
                id INTEGER PRIMARY KEY, provider_name TEXT, provider_type TEXT
            );
            CREATE TABLE higher_education_applications (
                id INTEGER PRIMARY KEY, application_cycle_id INTEGER, provider_id INTEGER,
                course_type TEXT, course_name TEXT, status TEXT
            );
            CREATE TABLE higher_education_package_segments (
                id INTEGER PRIMARY KEY, application_id INTEGER, teaching_provider_id INTEGER,
                course_type TEXT, course_name TEXT, segment_order INTEGER
            );
            CREATE TABLE higher_education_offers (
                id INTEGER PRIMARY KEY, application_id INTEGER, application_cycle_id INTEGER,
                package_segment_id INTEGER, status TEXT, accepted_at TEXT
            );
            CREATE TABLE offer_received_events (
                id INTEGER PRIMARY KEY, application_cycle_id INTEGER, student_id TEXT,
                higher_education_offer_id INTEGER
            );
            CREATE TABLE offer_received_event_state_events (
                id INTEGER PRIMARY KEY, offer_received_event_id INTEGER, state TEXT, occurred_at TEXT
            );
            INSERT INTO application_cycles VALUES
                (1,'LIN','initial','school_education','lin-intake','2025-12-11'),
                (2,'LIN','transfer','school_education',null,'2026-02-11'),
                (3,'CHEN','initial','higher_education',null,'2025-11-10'),
                (4,'OTHER','initial','higher_education',null,'2025-11-10');
            INSERT INTO higher_education_providers VALUES (10,'B University','University');
            INSERT INTO higher_education_applications VALUES
                (20,3,10,'Package','Study pathway','Offer Received'),
                (21,4,10,'Bachelor','University course','Offer Received');
            INSERT INTO higher_education_package_segments VALUES
                (30,20,10,'Foundation','Foundation course',1),
                (31,20,10,'Bachelor','Bachelor of Science',2);
        """)
        self.students = {
            'LIN': {'created_date': '2025-12-11', 'applying_year_level': 'Year 10', 'source_token': 'lin-intake'},
            'CHEN': {'created_date': '2025-11-10'},
        }

    def rows(self, metric):
        changes = self.conn.total_changes
        self.conn.execute('PRAGMA query_only=ON')
        try:
            return [row for row in load_student_metrics(self.conn, self.students) if row['metric'] == metric]
        finally:
            self.assertEqual(self.conn.total_changes, changes)

    def test_signed_at_intake_and_derived_stage(self):
        rows = {row['student_id']: row for row in self.rows('signed')}
        self.assertEqual(set(rows), {'LIN', 'CHEN'})
        self.assertEqual(rows['LIN']['date'], '2025-12-11')
        self.assertEqual(rows['LIN']['stages'], ('school',))
        self.assertIn('申请学段待核实', rows['LIN']['issue'])
        self.assertEqual(rows['CHEN']['stages'], ('higher',))
        self.assertEqual(education_stages('Year 5'), ('school', 'primary'))
        self.assertEqual(education_stages('school_education'), ('school',))
        self.assertEqual(education_stages('高中'), ('school', 'secondary'))
        self.assertEqual(education_stages('Undergraduate'), ('higher', 'bachelor'))

    def test_profile_edit_does_not_move_historic_intake_counts(self):
        self.students['LIN']['applying_year_level'] = 'Year 5'
        self.students['LIN']['updated_at'] = '2026-12-15'
        row = next(row for row in self.rows('signed') if row['student_id'] == 'LIN')
        self.assertEqual(row['date'], '2025-12-11')
        self.assertEqual(row['stages'], ('school',))
        self.assertIn('申请学段待核实', row['issue'])
        self.assertTrue(row['countable'])

    def test_exact_unchanged_intake_proves_original_grade(self):
        stamp = '2025-12-11T09:00:00+11:00'
        self.students['LIN'].update(created_date=stamp, updated_at=stamp)
        self.conn.execute('UPDATE application_cycles SET opened_at=? WHERE id=1', (stamp,))
        row = next(row for row in self.rows('signed') if row['student_id'] == 'LIN')
        self.assertEqual(row['stages'], ('school', 'secondary'))
        self.assertFalse(row['issue'])

    def test_exact_intake_with_unaudited_edit_retains_only_broad_stage(self):
        stamp = '2025-12-11T09:00:00+11:00'
        self.students['LIN'].update(created_date=stamp, updated_at='2025-12-12T09:00:00+11:00',
                                    applying_year_level='Year 5')
        self.conn.execute('UPDATE application_cycles SET opened_at=? WHERE id=1', (stamp,))
        row = next(row for row in self.rows('signed') if row['student_id'] == 'LIN')
        self.assertEqual(row['stages'], ('school',))
        self.assertTrue(row['issue'])

    def intake_with_grade_audit(self):
        self.students['LIN'].update(
            created_date='2025-12-11T09:00:00+11:00',
            updated_at='2026-01-15T06:00:00+00:00',
            applying_year_level='Year 5',
        )
        self.conn.executescript("""
            UPDATE application_cycles SET opened_at='2025-12-11T09:00:00+11:00' WHERE id=1;
            INSERT INTO student_change_logs VALUES
                (1,'LIN','applying_year_level','Year 10','Year 9','2026-01-15T15:00:00+11:00'),
                (2,'LIN','applying_year_level','Year 9','Year 5','2026-01-15T06:00:00+00:00'),
                (3,'LIN','current_year_level','Year 2','Year 3','2025-12-12T09:00:00+11:00'),
                (4,'OTHER','applying_year_level','Year 2','Year 4','2025-12-12T09:00:00+11:00');
        """)

    def test_intake_uses_the_oldest_consistent_grade_audit(self):
        self.intake_with_grade_audit()
        row = next(row for row in self.rows('signed') if row['student_id'] == 'LIN')
        self.assertEqual(row['date'], '2025-12-11')
        self.assertEqual(row['stages'], ('school', 'secondary'))
        self.assertFalse(row['issue'])

    def test_discontinuous_grade_audit_leaves_intake_stage_pending(self):
        self.intake_with_grade_audit()
        self.conn.execute("UPDATE student_change_logs SET old_value='Year 2' WHERE id=2")
        row = next(row for row in self.rows('signed') if row['student_id'] == 'LIN')
        self.assertEqual(row['stages'], ('school',))
        self.assertTrue(row['issue'])

    def test_grade_audit_requires_matching_intake_cycle_timestamp(self):
        self.intake_with_grade_audit()
        self.conn.execute("UPDATE application_cycles SET opened_at='2025-12-12T09:00:00+11:00' WHERE id=1")
        row = next(row for row in self.rows('signed') if row['student_id'] == 'LIN')
        self.assertEqual(row['stages'], ('school',))
        self.assertTrue(row['issue'])

    def test_coe_stage_uses_the_saved_letter_grade(self):
        self.conn.executescript("""
            ALTER TABLE coe_oshc ADD COLUMN letter_year_level TEXT;
            INSERT INTO coe_oshc (id,student_id,application_cycle_id,document_kind,school_name,letter_year_level)
                VALUES (72,'LIN',2,'COE','B School','Year 10');
            INSERT INTO transfer_coe_confirmations VALUES (72,2,72,'2026-02-05','confirmed');
        """)
        row, = self.rows('coe')
        self.assertEqual(row['stages'], ('school', 'secondary'))
        self.assertTrue(row['countable'])

    def test_ambiguous_intake_stage_is_flagged(self):
        self.conn.execute("INSERT INTO application_cycles VALUES (5,'LIN','initial','higher_education','other-token','2025-12-11')")
        self.students['LIN'].pop('source_token')
        row = next(row for row in self.rows('signed') if row['student_id'] == 'LIN')
        self.assertEqual(row['stages'], ())
        self.assertTrue(row['issue'])
        self.assertTrue(row['countable'])

    def test_coe_records_keep_history_and_require_valid_issue_date(self):
        self.conn.executescript("""
            INSERT INTO coe_oshc VALUES
                (1,'LIN',2,'COE',null,'B School','Year 10',null,'old.pdf','2026-02-01','2026-01-02',2),
                (2,'LIN',2,'COE',null,'B School','Year 10',null,'new.pdf','2026-02-01','2026-02-06',null),
                (3,'LIN',2,'COE',null,'B School','Year 10',null,'new.pdf','2026-02-01','2026-02-21',null),
                (4,'LIN',1,'COE',null,'B School','Year 10',null,'undated.pdf','2026-02-01','2026-02-21',null),
                (5,'LIN',2,'OSHC',null,'B School',null,null,'health.pdf','2026-02-01','2026-02-21',null),
                (6,'LIN',2,'InvalidRecord',null,'B School','Year 10',null,'err.pdf','2026-02-01','2026-02-21',null),
                (7,'OTHER',4,'COE',null,'Other School','Bachelor',null,'other.pdf','2026-02-01','2026-02-21',null);
            INSERT INTO transfer_coe_confirmations VALUES
                (11,2,1,'2026-01-01','cancelled'), (12,2,2,'2026-02-05','confirmed'),
                (13,2,3,'2026-02-05','confirmed'), (14,2,6,'2026-02-05','confirmed');
        """)
        rows = {row['source_id']: row for row in self.rows('coe')}
        self.assertEqual(set(rows), {'1', '2', '4'})
        self.assertEqual(rows['1']['date'], '2026-01-01')
        self.assertTrue(rows['1']['countable'])
        self.assertIn('已换发', rows['1']['status'])
        self.assertEqual(rows['2']['date'], '2026-02-05')
        self.assertEqual(rows['2']['school_key'], 'b school')
        self.assertEqual(rows['4']['date'], '')
        self.assertFalse(rows['4']['countable'])
        self.assertIn('签发日期', rows['4']['issue'])

    def test_ordinary_coe_uses_staff_confirmed_issue_date(self):
        self.conn.executescript("""
            ALTER TABLE coe_oshc ADD COLUMN coe_issued_date TEXT;
            INSERT INTO coe_oshc
                (id,student_id,application_cycle_id,document_kind,school_name,file_path,coe_issued_date)
                VALUES (80,'LIN',1,'COE','B School','ordinary.pdf','2026-02-08'),
                       (81,'LIN',1,'OSHC','B School','insurance.pdf','2026-02-08'),
                       (82,'LIN',1,'COE_CAAW','B School','combined.pdf','2026-02-09');
        """)
        rows = {row['source_id']: row for row in self.rows('coe')}
        self.assertEqual({'80', '82'}, set(rows))
        self.assertEqual('2026-02-08', rows['80']['date'])
        self.assertEqual('2026-02-09', rows['82']['date'])
        self.assertTrue(rows['80']['countable'])
        self.assertEqual('b school', rows['80']['school_key'])

    def test_conflicting_duplicate_dates_remain_pending(self):
        self.conn.executescript("""
            INSERT INTO coe_oshc VALUES
                (71,'LIN',2,'COE',null,'B School','Year 10',null,'same.pdf',null,'2026-02-21',null),
                (72,'LIN',2,'COE',null,'B School','Year 10',null,'same.pdf',null,'2026-02-21',null),
                (73,'LIN',2,'COE',null,'B School','Year 10',null,'same.pdf',null,'2026-02-21',null);
            INSERT INTO transfer_coe_confirmations VALUES
                (71,2,71,'2026-02-05','confirmed'), (72,2,72,'2026-02-06','confirmed'),
                (73,2,73,'2026-02-05','confirmed');
        """)
        record, = self.rows('coe')
        self.assertFalse(record['countable'])
        self.assertIn('日期互相冲突', record['issue'])

    def test_accepted_date_and_state_not_offer_received_date(self):
        self.conn.executescript("""
            INSERT INTO higher_education_offers VALUES
                (50,20,3,null,'Withdrawn','2026-03-31T14:15:00Z'),
                (51,20,3,null,'Received',null),
                (52,20,3,null,'Accepted','2026-04-07'),
                (53,21,4,null,'Accepted','2026-04-10'),
                (54,20,3,null,'Accepted',null);
            INSERT INTO offer_received_events VALUES (42,3,'CHEN',52);
            INSERT INTO offer_received_event_state_events VALUES (61,42,'INVALID_RECORD','2026-04-20');
        """)
        rows = {row['source_id']: row for row in self.rows('university')}
        self.assertEqual(set(rows), {'50','54'})
        self.assertEqual(rows['50']['date'], '2026-04-01')
        self.assertEqual(rows['50']['status'], '已撤回')
        self.assertEqual(rows['50']['school'], 'B University')
        self.assertEqual(rows['50']['href'], '/higher-education?report_offer_id=50#higher-education-offer-50')
        self.assertEqual(rows['50']['stages'], ('higher','foundation','bachelor'))
        self.assertTrue(rows['50']['countable'])
        self.assertFalse(rows['54']['countable'])
