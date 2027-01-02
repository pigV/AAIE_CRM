import unittest
from datetime import date
from types import SimpleNamespace
from unittest.mock import patch

from revenue.commission_policy import form_policy
from revenue.commission_receivables import conflicts, draft_reservations, unique_selection
from revenue.k12_annual import (_split_prior, instalment_amount, instalment_numbers,
                                split_instalments, term_covers)
from revenue.k12_automatic import automatic_review
from revenue.institution_commission_draft_views import _annual_review_form


class ContractPeriodTests(unittest.TestCase):
    def setUp(self):
        self.school = SimpleNamespace(target=("school", 16), uid="C", db=None)
        self.terms = dict(profile="standard", revision="v1", period="first_year", conditions="none",
                          start="2026-01-01", end="2028-12-31", rates={"standard": 1000})
        self.form = dict(policy_enabled="1", policy_reference="Clause 9", policy_reviewed="1",
                         policy_wait_days="0", policy_payment_trigger="invoice_date",
                         band_1_kind="fixed", band_1_amount="1000.01",
                         policy_share_1="33.33", policy_share_2="33.33", policy_share_3="33.34")

    def test_three_phases_reconcile_to_the_cent(self):
        policy = form_policy(self.form, self.terms, self.school.target)
        terms = dict(self.terms, rule_policy=policy)
        self.assertTrue(split_instalments(self.school, terms))
        self.assertEqual(instalment_numbers(terms), (1, 2, 3))
        html = _annual_review_form(dict(component_uid="A", split_instalments=True), terms, "/", lambda _: "")
        for i in range(1, 4):
            self.assertIn(f"第 {i} 期申领", html)
        saved, gross = [], 0
        for phase in policy["phases"]:
            number = phase["number"]
            fact = dict(instalment_no=number, portion=phase["share_basis_points"], year=2026,
                        contract_uid="C", contract_revision="v1", commencement_uid="A", grade="Year 8",
                        tier="standard", claimable_on=f"2026-0{number}-12")
            if number > 1:
                with self.assertRaisesRegex(ValueError, "前一期"):
                    _split_prior(fact, [], terms)
            prior = _split_prior(fact, saved, terms)
            gross += instalment_amount(1000000, prior, fact["portion"], 0, "none",
                                       fixed_cents=policy["bands"][0]["amount"])["gross_cents"]
            saved.append(fact)
        self.assertEqual(gross, 100001)
        with self.assertRaisesRegex(ValueError, "比例"):
            _split_prior(dict(fact, portion=5000), saved, terms)
        with self.assertRaisesRegex(ValueError, "晚于"):
            _split_prior(dict(fact, claimable_on="2026-01-12"), saved, terms)

    def test_reject_gaps_bad_totals_and_overlapping_bands(self):
        for changes in (dict(policy_share_2="", policy_share_3="66.67"), dict(policy_share_3="33"),
                        dict(band_2_kind="percent", band_2_amount="15")):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                form_policy({**self.form, **changes}, self.terms, self.school.target)

    def test_legacy_two_phase_contract(self):
        terms = dict(self.terms, conditions="12个月分两次支付佣金")
        self.assertTrue(split_instalments(self.school, terms))
        self.assertEqual(instalment_numbers(terms), (1, 2))

    def test_duplicate_draft_withdrawal_and_renewal(self):
        row = dict(student_id="S", component_uid="A", school_id=16, commission_year=2026, instalment_no=1)
        draft = dict(uid="D", lines=[row])
        reserved = draft_reservations([draft])
        self.assertTrue(conflicts(dict(row, component_uid="B"), reserved))
        self.assertFalse(conflicts(dict(row, instalment_no=2), reserved))
        self.assertFalse(conflicts(dict(row, commission_year=2027), reserved))
        self.assertFalse(conflicts(row, draft_reservations([dict(draft, withdrawal={"reason": "void"})])))
        self.assertFalse(conflicts(row, draft_reservations([draft], excluding="D")))
        with self.assertRaisesRegex(ValueError, "已有草稿"):
            unique_selection([row, dict(row, component_uid="B")])
        self.assertTrue(term_covers(dict(self.terms, period="each_year"), date(2026, 1, 1), date(2027, 2, 1), 2027))

    def test_registration_matching_precedes_tuition_and_rejects_ambiguity(self):
        first = dict(actual_commencement_date="2026-02-03", uid="start")
        row = ("2026-02-01", None, "Year 8", 7)
        def match(rows, commencement=first):
            return automatic_review(self.school, self.terms, dict(student_id="S"), rows,
                                    date(2026, 3, 1), commencement)
        with patch("revenue.k12_automatic._verified_enrolment", return_value=("Year 8", "proof")):
            self.assertIsNone(match([row], None))
            self.assertIsNone(match([row, row]))
            self.assertEqual(match([row])["enrolment_id"], 7)
