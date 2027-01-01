import json
import sqlite3
import tempfile
import unittest
from datetime import date
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

from school_rankings import migrate, school_import as importer
from school_rankings.school_pages import SITES, targets, collect


class SchoolPages(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name) / 'public'
        self.folder.mkdir()
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        migrate(self.db)
        st, sid, name, _, url = SITES['ormiston']
        with self.db:
            self.db.execute('insert into directory(id,name,state) values(?,?,?)', (sid, name, st))
        self.item = dict(site='ormiston', year=2025, url=url.format(year=2025),
                         stamp='2026-12-18T01:00:00+00:00')
        self.page = b'<title>Ormiston College Class of 2025</title>Median ATAR for the Class of 2025 stands at 91.50'

    def ingest(self, data):
        digest = sha256(data).hexdigest()
        (self.folder / digest).write_bytes(data)
        self.item['sha256'] = digest
        return importer.import_page(self.db, self.item, self.folder)

    def test_only_pending_and_semantic_replay(self):
        self.assertIsNotNone(self.ingest(self.page)[2])
        self.assertIsNone(self.ingest(self.page+b'<div>other</div>')[2])
        self.assertEqual(self.db.execute('select count(*) from facts').fetchone()[0], 1)
        self.assertEqual(self.db.execute('select count(*) from visible').fetchone()[0], 0)

    def test_changed_number_requires_review(self):
        self.ingest(self.page)
        self.assertEqual(self.ingest(self.page.replace(b'91.50', b'90.25'))[0], 'Blocked')
        self.assertEqual(self.db.execute('select value from facts').fetchone()[0], 91.5)

    def test_wrong_year_identity_and_units(self):
        for data in (self.page.replace(b'2025', b'2024'), self.page.replace(b'Ormiston', b'Other'),
                     self.page+b'%', self.page.replace(b'91.50', b'99.96'), self.page+b' '+self.page.replace(b'91.50', b'91.60')):
            with self.subTest(data=data), self.assertRaises(ValueError):
                self.ingest(data)

    def test_evidence_changed(self):
        self.ingest(self.page)
        (self.folder / self.item['sha256']).write_bytes(b'corrupt')
        with self.assertRaisesRegex(ValueError, '校验'):
            importer.import_page(self.db, self.item, self.folder)

    def test_no_directory_fallback(self):
        self.db.execute("update directory set state='SA'")
        with self.assertRaisesRegex(ValueError, '目录'):
            self.ingest(self.page)

    def test_url_allowlist(self):
        self.item['url'] = 'https://example.invalid/'
        (self.folder / 'school-receipt.json').write_text(json.dumps([self.item]))
        with patch.object(importer, 'ROOT', self.folder.parent/'rankings'), self.assertRaises(ValueError):
            importer.consume(self.db)

    def test_annual_targets(self):
        planned = list(targets(date(2027, 1, 2)))
        self.assertEqual({year for _, year, _ in planned}, {2026, 2027})
        self.assertEqual({SITES[k][0] for k, y, _ in planned if y == 2027}, set('ACT TAS QLD SA NT WA'.split()))

    def test_robots_disallow(self):
        calls = []
        def get(url):
            calls.append(url)
            return b'User-agent: *\nDisallow: /'
        with patch('builtins.print'):
            collect(self.folder, get)
        self.assertTrue(calls and all(u.endswith('/robots.txt') for u in calls))

    def test_unpublished(self):
        self.item['error'] = 'HTTP 404'
        self.assertEqual(importer.import_page(self.db, self.item, self.folder)[0], 'Pending')

    def test_no_year_bleed(self):
        page = b'<title>Rossmoyne Senior High School</title><h5>2025</h5><p>School Median ATAR of 91.5</p>'
        self.assertEqual(importer.extract('rossmoyne', 2026, page), {})
        self.assertEqual(importer.extract('rossmoyne', 2025, page), {'Median ATAR': 91.5})

    def test_rank_must_be_published_not_position(self):
        page = b'<title>Perth Modern School</title>The West Australian<table><thead><tr><th>YEAR</th><th>ACADEMIC LEAGUE RANKING</th></tr></thead><tbody><tr><td>2024</td><td>2nd+</td></tr></tbody></table>'
        self.assertEqual(importer.extract('perth', 2024, page), {'rank': 2})
        with self.assertRaises(ValueError):
            importer.extract('perth', 2024, page.replace(b'2nd+', b'PNO'))

