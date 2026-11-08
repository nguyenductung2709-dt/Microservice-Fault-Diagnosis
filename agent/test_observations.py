import copy
import unittest

from observations import metric_analysis, utc_time


class ObservationTests(unittest.TestCase):
    def test_timestamp_units_are_explicit_and_invalid_values_remain_unknown(self):
        expected = "2026-11-01T21:38:27.209Z"
        self.assertEqual(utc_time(1793569107.209), expected)
        self.assertEqual(utc_time(1793569107209000, 1e6), expected)
        self.assertEqual(utc_time("1793569107209000000", 1e9), expected)
        self.assertIsNone(utc_time("not-a-time"))

    def test_latency_uses_matched_sum_count_deltas_instead_of_cumulative_sum(self):
        total = {"metric": {"__name__": "http_server_request_duration_seconds_sum", "route": "/search"},
                 "values": [[10, "1000"], [20, "1001"], [30, "1002"]]}
        count = {"metric": {"__name__": "http_server_request_duration_seconds_count", "route": "/search"},
                 "values": [[10, "100"], [20, "110"], [30, "120"]]}
        different = {"metric": {**count["metric"], "route": "/other"},
                     "values": [[10, "100"], [20, "101"], [30, "102"]]}
        before = copy.deepcopy(total)
        result = metric_analysis(total, [total, different, count])
        self.assertEqual([row["mean_ms"] for row in result["mean_duration_intervals"]], [100, 100])
        self.assertEqual(result["paired_count_labels"]["route"], "/search")
        self.assertEqual(total, before)

    def test_counter_resets_and_intervals_without_requests_are_not_latency(self):
        total = {"metric": {"__name__": "rpc_duration_seconds_sum"},
                 "values": [[10, "100"], [20, "2"], [30, "2"]]}
        count = {"metric": {"__name__": "rpc_duration_seconds_count"},
                 "values": [[10, "1000"], [20, "2"], [30, "2"]]}
        result = metric_analysis(total, [total, count])
        self.assertTrue(result["changes_between_samples"][0]["reset"])
        self.assertIsNone(result["changes_between_samples"][0]["delta"])
        self.assertEqual(result["mean_duration_intervals"], [])


if __name__ == "__main__":
    unittest.main()
