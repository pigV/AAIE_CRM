import unittest

from revenue.rules import CommissionRuleEvaluator


class CommissionGstModesTests(unittest.TestCase):
    def test_fixed_commission_uses_contract_gst_mode(self):
        terms = [dict(instalment_no=1, academic_period="year_1", fixed_cents=11000, rate_basis_points=0)]
        for mode, expected in (("inclusive", (10000, 1000, 11000)), ("exclusive", (11000, 1100, 12100)),
                               ("none", (11000, 0, 11000))):
            with self.subTest(mode=mode):
                row, = CommissionRuleEvaluator().calculate(100000, terms, gst_mode=mode)
                self.assertEqual((row["net_cents"], row["gst_cents"], row["gross_cents"]), expected)
