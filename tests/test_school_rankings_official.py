"""Two official feeds. Offline, no CRM data and no connection to a live website."""
import io
import json
from datetime import date
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import openpyxl
from school_rankings import migrate
from school_rankings import official as api, official_fetch as net


UID = "12345678-aaaa-bbbb-cccc-012345678901"
URL = net.school_url(UID,2025)
BOOK = "https://www.bsss.act.edu.au/__data/assets/excel_doc/0123/123456/2025_public_certification_data.xlsx"
INDEX = f'<a href="{BOOK}">2025 Public Certification Data</a>'.encode()
POLICY = b"User-agent: *\nAllow: /"
PAGE = """<h1>Test College (Brisbane) — 2025</h1>
<p>Senior Education Profile (SEP)</p><strong>7 students</strong>
<p>Queensland Certificate of Education</p><span>QCE</span><p>5 students</p>""".encode()


def workbook(name="Test Senior College",duplicate=False):
    x = openpyxl.Workbook()
    x.active.title="Data Dictionary"
    x.active.append(["homeschoolcode",f"TEST - {name}."])
    cert=x.create_sheet("Table 1 Cert Stats")
    cert.append(["homeschoolcode","Sector","TES","Gender","Package","SSCTotal"])
    cert.append(["TEST","Public","Yes","All","Standard",53])
    cert.append(["TEST","Public","No","All","Standard",17])
    cert.append(["TEST","Public","No","All","Abridged",4])
    cert.append(["TEST","Public","No","F","Standard",7])
    cert.append(["UNKN","Other","Yes","All","Standard",77])
    if duplicate:
        cert.append(["TEST","Public","Yes","All","Standard",53])
    ast=x.create_sheet("Table 3 AST Stats")
    ast.append(["HomeSchoolCode","SatASTTotal"])
    ast.append(["TEST",52])
    buf=io.BytesIO()
    x.save(buf)
    x.close()
    return buf.getvalue()


class OfficialFeeds(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name).resolve()/"rankings"
        self.folder=self.root.parent/"public"/"official"
        self.folder.mkdir(parents=True)
        self.db=sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.row_factory=sqlite3.Row
        migrate(self.db)
        with self.db:
            self.db.executemany("insert into directory(id,state,name) values(?,?,?)",
                                [(-1,"QLD","Test College"),(-2,"ACT","Test Senior College")])
        self.keys={"ACT":{"TEST":(-2,"Test Senior College","TEST")},
                   "QLD":{UID:(-1,"Test College","Test College (Brisbane)")}}
        mocked=patch.object(api,"identities",side_effect=lambda db,state:self.keys[state])
        mocked.start()
        self.addCleanup(mocked.stop)

    def fetch(self, page=PAGE, book=None, index=INDEX, policy=POLICY):
        def get(url):
            if url.endswith("/robots.txt"):
                return policy
            if url==net.BSSS:
                return index
            if url==BOOK:
                return workbook() if book is None else book
            self.assertEqual(url,URL)
            return page
        return net.collect(self.folder,[[UID,2025]],get,lambda _:None)

    def counts(self):
        return tuple(self.db.execute("select count(*) from "+t).fetchone()[0]
                     for t in ("facts","batches","visible","runs"))

    def test_success_replay_and_fresh_receipt(self):
        self.fetch()
        api.consume(self.db,self.root)
        self.assertEqual(self.counts(),(5,2,0,2))
        self.assertEqual(sorted(x[0] for x in self.db.execute("select value from facts")),[5,7,17,52,53])
        api.consume(self.db,self.root)
        self.assertEqual(self.counts(),(5,2,0,2))
        self.fetch()
        api.consume(self.db,self.root)
        self.assertEqual(self.counts(),(5,2,0,4))
        self.assertFalse(self.db.execute("select 1 from facts where issue!='' or verification!='Pending'").fetchone())

    def test_403_stops_host_and_keeps_previous_data(self):
        self.fetch()
        api.consume(self.db,self.root)
        calls=[]
        def deny(url):
            calls.append(url)
            raise ValueError("HTTP 403")
        net.collect(self.folder,[[UID,2025]],deny)
        self.assertEqual(len(calls),2)
        self.assertTrue(all(url.endswith("/robots.txt") for url in calls))
        api.consume(self.db,self.root)
        self.assertEqual(self.counts(),(5,2,0,4))
        self.assertEqual(self.db.execute("select count(*) from runs where status='Blocked' and detail like '%403%'").fetchone()[0],2)

    def test_robots_denial(self):
        items=self.fetch(policy=b"User-agent: *\nDisallow: /")
        self.assertTrue(all(i.get("error") for i in items))

    def test_html_instead_of_workbook(self):
        self.fetch(book=b"<html>Just a moment...</html>")
        api.consume(self.db,self.root)
        self.assertEqual(self.counts(),(2,1,0,2))

    def test_ambiguous_or_offsite_link(self):
        for index in (INDEX.replace(b"2025 Public",b"2024 Public"),INDEX.replace(b"www.bsss.act.edu.au",b"example.org"),
                      INDEX+INDEX.replace(b"123456",b"123457")):
            with self.assertRaises(ValueError):
                net.files(index)

    def test_bad_code_or_duplicate_row(self):
        for book in (workbook("Other School"),workbook(duplicate=True)):
            self.fetch(book=book)
            api.consume(self.db,self.root)
        self.assertEqual(self.counts(),(2,1,0,4))

    def test_qld_title_year_missing_zero_and_totals(self):
        r=dict(url=URL,uid=UID,year=2025)
        for p in (PAGE.replace(b"Test College",b"North Test College"),PAGE.replace(b"2025",b"2024"),
                  PAGE.replace(b"5 students",b"8 students"),PAGE.replace(b"5 students",b"not reported")):
            with self.assertRaises(ValueError):
                list(api.qld(p,r,self.keys["QLD"]))
        rows=list(api.qld(PAGE.replace(b"5 students",b"0 students"),r,self.keys["QLD"]))
        self.assertEqual(rows[-1][-1],0)

    def test_no_arbitrary_url(self):
        for value in ("", "x/../../","bad.example","a"*35):
            with self.assertRaises(ValueError):
                net.school_url(value,2025)

    def test_digest_mismatch(self):
        raw=self.fetch()
        (self.folder/raw[1]["records"][0]["sha256"]).write_bytes(b"modified")
        api.consume(self.db,self.root)
        self.assertEqual(self.counts(),(3,1,0,2))

    def test_changed_qce_preserves_all_prior_values(self):
        self.fetch()
        api.consume(self.db,self.root)
        self.fetch(page=PAGE.replace(b"5 students",b"6 students"))
        api.consume(self.db,self.root)
        self.assertEqual(self.counts(),(5,2,0,4))
        self.assertEqual(self.db.execute("select value from facts where metric='QCE awards'").fetchone()[0],5)
        self.assertIn("冲突",self.db.execute("select detail from runs order by id desc limit 1").fetchone()[0])

    def test_approved_input_distinct_from_blocked_download(self):
        self.fetch()
        archive=self.root/"official-approved"
        archive.parent.mkdir()
        self.folder.rename(archive)
        self.folder.mkdir()
        self.fetch(policy=b"<html>challenge</html>")
        api.consume(self.db,self.root)
        api.consume(self.db,self.root)
        self.assertEqual(self.counts(),(5,2,0,4))
        self.assertEqual(self.db.execute("select count(*) from runs where status='Blocked'").fetchone()[0],2)

    def test_empty_network_plan_and_rotation(self):
        api.prepare(self.db,self.folder,date(2025,12,20),True)
        self.assertEqual(json.loads((self.folder/"plan.json").read_bytes()),[[UID,2025],[UID,2024]])

    def test_missing_year_does_not_starve_previous_year(self):
        def get(url):
            if url.endswith("/robots.txt"):
                return POLICY
            if url==net.BSSS:
                return INDEX
            if url==BOOK:
                return workbook()
            if url.endswith("year=2024"):
                raise ValueError("HTTP 404")
            return PAGE
        net.collect(self.folder,[[UID,2024],[UID,2025]],get,lambda _:None)
        api.consume(self.db,self.root)
        self.assertEqual(self.counts(),(5,2,0,2))
        run=self.db.execute("select status,detail from runs where state='QLD'").fetchone()
        self.assertEqual(run["status"],"Pending")
        self.assertIn("404",run["detail"])

    def test_no_import_for_wrong_snapshot_year(self):
        data=self.fetch()
        data[0]["records"][0]["year"]=2024
        net.write_json(self.folder/"receipt.json",data)
        api.consume(self.db,self.root)
        self.assertEqual(self.counts(),(2,1,0,2))

    def test_network_challenge_stops_only_one_host(self):
        calls=[]
        def get(url):
            calls.append(url)
            if url.endswith("/robots.txt"):
                return POLICY
            if url==net.BSSS:
                return INDEX
            if url==BOOK:
                return workbook()
            raise ValueError("HTTP 403")
        net.collect(self.folder,[[UID,2025],[UID,2024]],get,lambda _:None)
        self.assertEqual(calls[-1],URL)
        api.consume(self.db,self.root)
        self.assertEqual(self.counts(),(3,1,0,2))
