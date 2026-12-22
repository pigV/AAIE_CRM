from pathlib import Path
import re
import unittest


class StudentManagementCompactTableUITests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.css = Path("assets/student-management-application-summary-v1.css").read_text(encoding="utf-8")
        cls.desktop_css, cls.mobile_css = cls.css.split("@media (max-width: 560px)", 1)

    def rules_containing(self, selector_fragment, css):
        return [
            body for selector, body in re.findall(r"([^{}]+)\{([^{}]*)\}", css)
            if selector_fragment in selector
        ]

    def assert_rule(self, selector, *declarations, css=None):
        bodies = self.rules_containing(selector, self.css if css is None else css)
        self.assertTrue(
            any(all(declaration in body for declaration in declarations) for body in bodies),
            f"Missing rule with {declarations!r} for {selector!r}",
        )

    def test_default_table_uses_available_width_without_local_scrolling(self):
        self.assert_rule(".student-management-table-wrap", "overflow: visible", "max-width: 100%", css=self.desktop_css)
        self.assert_rule(".student-management-table",
                         "width: 100%", "min-width: 0", "table-layout: fixed", css=self.desktop_css)

    def test_long_names_and_stage_labels_can_wrap(self):
        self.assert_rule(".student-management-table :is(th, td)", "overflow-wrap: anywhere", "white-space: normal")
        self.assert_rule(".student-stage-badge", "max-width: 100%", "white-space: normal")

    def test_mobile_grid_expands_without_capping_wrapped_text(self):
        self.assert_rule(".student-management-table td", "display: grid", "height: auto !important",
                         "max-height: none", css=self.mobile_css)
        self.assert_rule(".student-management-table-wrap", "overflow: visible", css=self.mobile_css)
        for column in range(1, 11):
            with self.subTest(column=column):
                self.assert_rule(f":is(th, td):nth-child({column})", "width: 100%", "min-width: 0",
                                 css=self.mobile_css)

    def test_desktop_typography_and_edit_control_remain_readable(self):
        self.assert_rule(".student-management-table td code", "font-variant-numeric: tabular-nums")
        self.assert_rule(".student-name-link", "font-size: 14px")
        self.assert_rule(".student-actions-cell .button-link", "min-height: 30px")

    def test_page_requests_a_versioned_student_management_stylesheet(self):
        source = Path("app.py").read_text(encoding="utf-8")
        self.assertRegex(source, r'/assets/student-management-application-summary-v1\.css\?v=[1-9]\d*"')


if __name__ == "__main__":
    unittest.main()
