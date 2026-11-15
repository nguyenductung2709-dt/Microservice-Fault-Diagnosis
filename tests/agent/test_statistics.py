import unittest

from statistics_utils import bootstrap_mean_ci, case_scores, paired_difference


class StatisticsTests(unittest.TestCase):
    def test_repeats_are_averaged_within_a_case_before_resampling(self):
        rows = [{'case': 'a', 'ok': True}, {'case': 'a', 'ok': False}, {'case': 'b', 'ok': True}, {'case': 'c', 'ok': None}]
        self.assertEqual(case_scores(rows, lambda r: r['ok']), {'a': .5, 'b': 1.0})

    def test_interval_contains_the_mean_and_narrows_with_more_cases(self):
        few = bootstrap_mean_ci([1, 0, 1, 1])
        many = bootstrap_mean_ci([1, 0, 1, 1] * 10)
        self.assertTrue(few['low'] <= few['mean'] <= few['high'])
        self.assertLess(many['high'] - many['low'], few['high'] - few['low'])
        self.assertEqual(bootstrap_mean_ci([1.0, 1.0])['low'], 1.0)
        self.assertIsNone(bootstrap_mean_ci({}))

    def test_paired_difference_uses_only_shared_cases_and_counts_wins(self):
        result = paired_difference({'a': 1.0, 'b': 1.0, 'c': .5, 'x': 0.0}, {'a': 0.0, 'b': 1.0, 'c': 1.0, 'y': 1.0})
        self.assertEqual((result['cases'], result['first_better'], result['second_better'], result['ties']), (3, 1, 1, 1))
        self.assertAlmostEqual(result['mean'], (1 + 0 - .5) / 3)
        self.assertIsNone(paired_difference({'a': 1}, {'b': 1}))


if __name__ == '__main__':
    unittest.main()
