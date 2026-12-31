"""Exercise Offer versions through the review, card and acceptance entry points."""
import io
from pathlib import Path
import unittest

import app
from offer_acceptance import OfferAcceptanceError, accept_offer_document, withdraw_offer_acceptance_and_selection
from offer_versions import link_existing_versions, version_links
from student_lifecycle.presentation import load_record_contexts
from tests import test_business_change_school_chain as fixture


class OfferVersionTests(unittest.TestCase):
    def setUp(self):
        source = self.source = fixture.SchoolMaterialChainTests()
        source.setUp()
        self.addCleanup(source.doCleanups)
        self.db, self.handler, self.student = source.db, source.h, source.sid
        self.actor = dict(source.actor, can_manage_offer=True)
        self.handler.json_response = lambda data, status=200: (status, data)
        city = self.db.execute("INSERT INTO school_cities(city_name,state) VALUES('Version Test City','VIC')")
        self.db.execute("""
            INSERT INTO schools(school_name,city_id,sector_key,school_type,state,created_at,updated_at)
            VALUES(?,?,'public','Secondary','VIC',?,?)
        """, (source.school, city, source.stamp, source.stamp))

    def review(self, kind, *, version_of=None, start="2027-01-27"):
        context = {"school_name": self.source.school}
        if version_of:
            context["offer_version_of"] = str(version_of)
        return self.source.review("Offer", kind, context,
                                  extra={"extract_course_start_date_0": start})

    def offer_id(self, document):
        return self.db.one("SELECT id FROM offers WHERE offer_file_path=?", (document["file_path"],))[0]

    def assert_download(self, offer_id, role, document):
        handler = self.handler
        handler.query = {"version": [role]}
        handler.require = lambda unused: True
        handler.send_response = lambda status: self.assertEqual(200, status)
        handler.send_header = lambda *args: None
        handler.end_headers = lambda: None
        handler.wfile = io.BytesIO()
        handler.offer_download("GET", offer_id)
        self.assertEqual(Path(document["file_path"]).read_bytes(), handler.wfile.getvalue())

    def card(self):
        rows = self.db.all("SELECT * FROM offers WHERE student_id=?", (self.student,))
        with self.db.read_snapshot() as connection:
            self.handler._student_lifecycle_record_contexts = load_record_contexts(
                connection, self.student, "offer", [row["id"] for row in rows],
            )
        return self.handler.offer_panel(self.student, rows)

    def test_unsigned_acceptance_survives_signed_upload_and_both_files_download(self):
        unsigned = self.review("Offer")
        root = self.offer_id(unsigned)
        with self.db.transaction() as connection:
            accept_offer_document(connection, self.student, root, self.actor)
        before = self.db.one("SELECT count(*) FROM offer_acceptance_history")[0]
        signed = self.review("SignedOffer", version_of=root)
        self.assertEqual(1, self.db.one("SELECT count(*) FROM offers")[0])
        self.assertEqual(before, self.db.one("SELECT count(*) FROM offer_acceptance_history")[0])
        self.assertEqual("accepted", self.db.one("SELECT offer_status FROM offers WHERE id=?", (root,))[0])
        self.assertEqual(1, self.card().count('class="student-file-record offer-record-card'))
        self.assertIn("撤回此 Offer 接受", self.card())
        self.assert_download(root, "unsigned", unsigned)
        self.assert_download(root, "signed", signed)
        with self.db.transaction() as connection:
            withdraw_offer_acceptance_and_selection(connection, self.student, root, self.actor, reason="Synthetic")
        self.assertIn("设为已接受", self.card())

    def test_signed_first_and_unsigned_later_never_accept_automatically(self):
        signed = self.review("SignedOffer")
        root = self.offer_id(signed)
        unsigned = self.review("Offer", version_of=root)
        row = self.db.one("SELECT offer_status,offer_file_path,signed_offer_file_path FROM offers WHERE id=?", (root,))
        self.assertEqual(("signed", unsigned["file_path"], signed["file_path"]), tuple(row))
        self.assertEqual(0, self.db.one("SELECT count(*) FROM offer_acceptance_history")[0])
        self.assert_download(root, "unsigned", unsigned)
        self.assert_download(root, "signed", signed)

    def test_existing_pair_is_one_card_and_historical_id_shares_the_acceptance(self):
        unsigned, signed = self.review("Offer"), self.review("SignedOffer")
        one, two = self.offer_id(unsigned), self.offer_id(signed)
        same_school = self.offer_id(self.review("Offer", start="2028-01-27"))
        with self.db.transaction() as connection:
            with self.assertRaises(OfferAcceptanceError):
                link_existing_versions(connection, self.student, same_school, two, actor_id=1, stamp=self.source.stamp)
            accept_offer_document(connection, self.student, one, self.actor)
            self.assertEqual(one, link_existing_versions(connection, self.student, two, one, actor_id=1,
                                                        stamp=self.source.stamp))
            self.assertEqual({two: one}, version_links(connection, self.student))
            from dashboard_confirmed_stages import load_offer_followups
            self.assertEqual([same_school], [row["id"] for row in load_offer_followups(connection)
                                             if row["student_id"] == self.student])
            self.assertTrue(accept_offer_document(connection, self.student, two, self.actor).unchanged)
            result = withdraw_offer_acceptance_and_selection(
                connection, self.student, two, self.actor, reason="Synthetic",
            )
            self.assertEqual(one, result.offer_id)
        page = self.card()
        self.assertEqual(2, page.count('class="student-file-record offer-record-card'))
        self.assertIn(f'/offers/{one}/download?version=unsigned', page)
        self.assertIn(f'/offers/{one}/download?version=signed', page)
        self.assertNotIn(f'id="offer-card-{two}"', page)
        self.assertIn(f'id="offer-card-{same_school}"', page)
        self.assertEqual(2, self.db.one("SELECT count(*) FROM offer_acceptance_history")[0])
        self.assertEqual(0, self.db.one("SELECT count(*) FROM cycle_final_acceptances")[0])
