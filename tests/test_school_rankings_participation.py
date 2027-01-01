import unittest
from school_rankings import validate, UNITS


class ParticipationTest(unittest.TestCase):
    def test_atar_receipt_percentage(self):
        row = dict(state='VIC', year='2026', metric='ATAR participation', scope='VCE · 获得 ATAR 的比例',
                   kind='school', source='School', evidence='school announcement', value='96', total='98')
        self.assertEqual(UNITS[row['metric']], '%')
        self.assertEqual(validate(row), (96.0, 2026, 98))
        for invalid in (dict(unit='人'), dict(value='101'), dict(value='-1')):
            with self.assertRaises(ValueError):
                validate(dict(row, **invalid))


    def test_denominator_labels(self):
        from school_rankings.views import coverage
        self.assertEqual(coverage(dict(metric="ATAR participation", total=98)), "98 人")
        self.assertEqual(coverage(dict(metric="rank", total=150)), "150 所学校")
        self.assertEqual(coverage(dict(metric="rank", total=None)), "未知")
