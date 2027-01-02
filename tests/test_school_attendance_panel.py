import unittest

from revenue.views import _school_attendance_panel


class SchoolAttendancePanelTests(unittest.TestCase):
    def test_coe_proof_requires_permission_and_desktop(self):
        course = dict(uid="course", school_name="Test & School", course_name="English", course_kind="language",
                      coe_date="2027-01-01", expected_date=None, actual_commencement_date=None, proof_uid=None,
                      coe_document_id=12, school_enrolment_id=9,
                      enrolments=[dict(id=9, year_level_snapshot="Y7", start_date="2027-01-01")])
        for permission, mobile in ((True, False), (False, False), (True, True)):
            with self.subTest(permission=permission, mobile=mobile):
                html = _school_attendance_panel(dict(school_courses=[course], can_confirm_coe=permission),
                                                "csrf", "token", mobile=mobile)
                self.assertIn("Test &amp; School", html)
                self.assertEqual('name="coe_document_id"' in html, permission and not mobile)
                self.assertEqual('name="attendance_verified"' in html, permission and not mobile)
