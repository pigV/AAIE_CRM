"""Real HTTP regression on the named synthetic fixture; never targets production.

Run with LANGUAGE_SCHOOL_ACCEPTANCE=1 and the task staging services running.
"""
from contextlib import closing
from html.parser import HTMLParser
import http.cookiejar
import json
import os
from pathlib import Path
import sqlite3
import unittest
import urllib.error
import urllib.parse
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT.parent / 'language-schools-browser-20261208/STAGING_DATA'
BASE_URL = 'http://127.0.0.1:18960'


class Form(HTMLParser):
    def __init__(self, content):
        super().__init__()
        self.values = {}
        self.select = None
        self.options = []
        self.active = False
        self.last_select = None
        self.hint_for = None
        self.hints = {}
        self.feed(content)

    def handle_starttag(self, tag, attributes):
        a = dict(attributes)
        if tag == 'form':
            self.active = a.get('action') == '/schools/1082/basic'
        if not self.active:
            return
        if tag == 'input' and a.get('name'):
            if a.get('type') in {'checkbox','radio'} and 'checked' not in a:
                return
            self.values.setdefault(a['name'], []).append(a.get('value',''))
        if tag == 'select':
            self.select = a.get('name')
            self.options = []
        if tag == 'option' and self.select:
            self.options.append((a.get('value',''), 'selected' in a))
        if tag == 'small':
            self.hint_for = self.last_select

    def handle_data(self, data):
        if self.active and self.hint_for:
            self.hints[self.hint_for] = self.hints.get(self.hint_for,'') + data

    def handle_endtag(self, tag):
        if tag == 'select' and self.active and self.select:
            selected = [value for value, chosen in self.options if chosen]
            self.values[self.select] = selected or [self.options[0][0]]
            self.last_select = self.select
            self.select = None
        if tag == 'small':
            self.hint_for = None
        if tag == 'form':
            self.active = False


@unittest.skipUnless(os.environ.get('LANGUAGE_SCHOOL_ACCEPTANCE') == '1', 'requires explicitly enabled synthetic HTTP fixture')
class LanguageSchoolEditingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.database = FIXTURE / 'database/staging.db'
        cls.catalog = json.loads((ROOT/'config/language_school_catalog_v1.json').read_text())
        jar = http.cookiejar.CookieJar()
        cls.client = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
        with cls.client.open(BASE_URL+'/health') as response:
            health = json.load(response)
        assert health['environment'] == 'staging' and health['database_path'] == str(cls.database)
        cls.client.open(BASE_URL+'/login', urllib.parse.urlencode({'username':'school_acceptance','password':'SchoolAcceptance!2026'}).encode()).close()

    def setUp(self):
        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute("UPDATE schools SET school_name='Hawthorn Melbourne',school_name_english='Hawthorn Melbourne',school_name_display='Hawthorn Melbourne',school_type='Private Language School',sector_key='private',state_senior_certificate='Unknown',offers_ib='Unknown',aeas_required='Unknown',idat_required='Unknown',ielts_required='Unknown',interview_required='Unknown',basic_info_json=? WHERE id=1082", (json.dumps({'institution_type':'private_language_school','aliases':['Hawthorn-Melbourne']}),))
            connection.execute('UPDATE schools SET basic_info_json=? WHERE id=1083', (json.dumps({'institution_type':'private_language_school','aliases':['Melbourne Language Center','MLC']}),))
            connection.commit()

    def page(self, path):
        with self.client.open(BASE_URL+path) as response:
            return response.read().decode()

    def row(self):
        with closing(sqlite3.connect(self.database)) as connection:
            connection.row_factory = sqlite3.Row
            return dict(connection.execute('SELECT * FROM schools WHERE id=1082').fetchone())

    def save(self, changes=None):
        form = Form(self.page('/schools/1082?mode=edit#basic')).values
        self.assertIn('csrf', form)
        for key,value in (changes or {}).items():
            form[key] = [value]
        with self.client.open(BASE_URL+'/schools/1082/basic', urllib.parse.urlencode(form,doseq=True).encode()) as response:
            self.assertIn('学校基本信息已保存', response.read().decode())
        return self.row()

    def test_view_keeps_unknown_ib_instead_of_rendering_no(self):
        self.assertEqual(['Unknown'], Form(self.page('/schools/1082')).values['offers_ib'])

    def test_exam_controls_represent_unknown_independently(self):
        form = Form(self.page('/schools/1082?mode=edit')).values
        self.assertEqual(['Unknown'], form.get('aeas_required'))
        self.assertEqual(['Unknown'], form.get('idat_required'))
        self.assertEqual(['Unknown'], form.get('ielts_required'))

    def test_unchanged_save_does_not_invent_certificate_or_admission_requirements(self):
        row = self.save()
        for field in ['state_senior_certificate','offers_ib','aeas_required','idat_required','ielts_required','interview_required']:
            with self.subTest(field=field):
                self.assertEqual('Unknown', row[field])

    def test_unchanged_save_keeps_language_classification(self):
        self.assertEqual('Private Language School', self.save()['school_type'])

    def test_unchanged_save_keeps_existing_display_alias(self):
        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute("UPDATE schools SET school_name='Hawthorn Melbourne (Language)',school_name_display='Hawthorn Melbourne (Language)' WHERE id=1082")
            connection.commit()
        row=self.save()
        self.assertEqual(('Hawthorn Melbourne (Language)','Hawthorn Melbourne (Language)'),(row['school_name'],row['school_name_display']))

    def test_repeated_save_keeps_language_classification_and_unknown_values(self):
        self.save()
        row=self.save()
        self.assertEqual(('Private Language School','Unknown','Unknown'),(row['school_type'],row['state_senior_certificate'],row['offers_ib']))

    def test_confirmed_mixed_exam_requirements_remain_representable(self):
        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute("UPDATE schools SET aeas_required='Yes',idat_required='No',ielts_required='Unknown' WHERE id=1082")
            connection.commit()
        row=self.save()
        self.assertEqual(('Yes','No','Unknown'),(row['aeas_required'],row['idat_required'],row['ielts_required']))

    def test_explicit_language_requirement_changes_are_saved(self):
        row=self.save({'offers_ib':'No','aeas_required':'No','idat_required':'Unknown','ielts_required':'Yes','interview_required':'No'})
        self.assertEqual(('No','No','Unknown','Yes','No'),(row['offers_ib'],row['aeas_required'],row['idat_required'],row['ielts_required'],row['interview_required']))

    def test_sector_change_retains_language_school_identity(self):
        row=self.save({'school_type':'Public'})
        self.assertEqual(('public','Public Language School','Unknown'),(row['sector_key'],row['school_type'],row['interview_required']))

    def test_language_marker_survives_a_legacy_plain_private_type(self):
        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute("UPDATE schools SET school_type='Private' WHERE id=1082")
            connection.commit()
        self.assertEqual('Private Language School',self.save()['school_type'])

    def test_original_center_alias_is_searchable(self):
        result=self.page('/schools/library?'+urllib.parse.urlencode({'state':'VIC','sector':'private','school_name_query':'Melbourne Language Center'}))
        self.assertIn('href="/schools/1083"',result)

    def test_alias_search_remains_scoped_to_state(self):
        result=self.page('/schools/library?'+urllib.parse.urlencode({'state':'NSW','sector':'private','school_name_query':'Melbourne Language Center'}))
        self.assertNotIn('href="/schools/1083"',result)

    def test_invalid_metadata_does_not_break_ordinary_name_search(self):
        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute("UPDATE schools SET basic_info_json='not-json' WHERE id=1082")
            connection.commit()
        self.assertIn('href="/schools/1082"',self.page('/schools/library?school_name_query=Hawthorn'))

    def test_k12_language_support_does_not_disable_existing_defaults(self):
        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute("UPDATE schools SET school_type='Private',basic_info_json='{}',has_on_campus_language_program='Yes' WHERE id=1082")
            connection.commit()
        row=self.save()
        self.assertEqual(('Private','VCE','No','No'),(row['school_type'],row['state_senior_certificate'],row['offers_ib'],row['aeas_required']))

    def test_missing_or_blank_sector_is_rejected_without_reclassifying(self):
        for value in (None,''):
            with self.subTest(value=value):
                form=Form(self.page('/schools/1082?mode=edit')).values
                if value is None:
                    form.pop('school_type')
                else:
                    form['school_type']=[value]
                with self.client.open(BASE_URL+'/schools/1082/basic',urllib.parse.urlencode(form,doseq=True).encode()) as response:
                    content=response.read().decode()
                self.assertNotIn('学校基本信息已保存',content)
                self.assertIn('school_type 为必填项',content)
                self.assertEqual(('private','Private Language School'),(self.row()['sector_key'],self.row()['school_type']))

    def test_explicit_k12_metadata_overrides_english_support_description(self):
        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute("UPDATE schools SET school_type='Private K12 with English support',basic_info_json=? WHERE id=1082",(json.dumps({'institution_type':'k12_private'}),))
            connection.commit()
        row=self.save()
        self.assertEqual(('Private','VCE','No'),(row['school_type'],row['state_senior_certificate'],row['offers_ib']))

    def test_legacy_k12_english_support_description_is_not_language_identity(self):
        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute("UPDATE schools SET school_type='Private K12 with English support',basic_info_json='{}' WHERE id=1082")
            connection.commit()
        self.assertEqual('Private',self.save()['school_type'])

    def test_non_string_institution_metadata_does_not_break_detail(self):
        for value in (['k12_private'],{'kind':'k12_private'}):
            with self.subTest(value=value):
                with closing(sqlite3.connect(self.database)) as connection:
                    connection.execute("UPDATE schools SET school_type='Private',basic_info_json=? WHERE id=1082",(json.dumps({'institution_type':value}),))
                    connection.commit()
                try:
                    with self.client.open(BASE_URL+'/schools/1082') as response:
                        status=response.status
                except urllib.error.HTTPError as response:
                    status=response.code
                self.assertEqual(200,status)

    def test_language_interview_hint_does_not_apply_public_k12_rules(self):
        form=Form(self.page('/schools/1082?mode=edit'))
        self.assertNotIn('公校',form.hints.get('interview_required',''))

    def test_sector_change_updates_metadata_without_losing_aliases_or_provenance(self):
        metadata={'institution_type':'private_language_school','aliases':['Hawthorn-Melbourne'],'maintenance_batch':'test','official_verified_on':'2026-12-08'}
        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute('UPDATE schools SET basic_info_json=? WHERE id=1082',(json.dumps(metadata),))
            connection.commit()
        row=self.save({'school_type':'Public'})
        expected={**metadata,'institution_type':'public_language_school'}
        self.assertEqual(expected,json.loads(row['basic_info_json']))


if __name__ == '__main__':
    unittest.main(verbosity=2)
