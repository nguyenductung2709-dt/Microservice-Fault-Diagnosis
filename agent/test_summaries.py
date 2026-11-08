import json
import unittest

from summaries import summarize


class SummaryTests(unittest.TestCase):
    def setUp(self):
        self.rows = {"logs.json": [
            {"timestamp_unix_ns": str(second * 10**9), "line": json.dumps({
                "service.name": service, "event": "profile.lookup.completed", "duration_ms": duration,
                "requested_hotel_count": 3, "cache_hit_hotel_count": 3 - misses, "cache_miss_hotel_count": misses})}
            for second, service, duration, misses in ((0, "profile", 2, 0), (5, "profile", 40, 3),
                                                     (6, "other", 1000, 3), (10, "profile", 1000, 3))],
            "traces.json": [{"service_name": "profile", "operationName": "mongo_profile",
                             "startTime": 5000000, "duration": 40000}]}

    def query(self, file="logs.json", operation="profile.lookup.completed", **extra):
        args = {"service": "profile", "start_utc": "1970-01-01T00:00:00Z",
                "end_utc": "1970-01-01T00:00:10Z", "buckets": 2, **extra}
        return summarize(self.rows, file, operation=operation, **args)

    def test_windows_preserve_original_indices_and_exclude_other_services_and_end_boundary(self):
        before, after = self.query()["buckets"]
        self.assertEqual((before["count"], after["count"]), (1, 1))
        self.assertEqual((before["cache_miss_fraction"], after["cache_miss_fraction"]), (0, 1))
        self.assertEqual(after["original_indices"]["most_cache_misses"], 1)
        self.assertEqual(after["p95_ms"], 40)

    def test_trace_durations_are_milliseconds_and_empty_windows_are_explicit(self):
        before, after = self.query(file="traces.json", operation="mongo_profile")["buckets"]
        self.assertEqual(before["count"], 0)
        self.assertIsNone(before["mean_ms"])
        self.assertEqual(after["mean_ms"], 40)
        self.assertEqual(after["original_indices"]["slowest"], 0)

    def test_invalid_windows_and_unbounded_queries_are_rejected(self):
        for args in ({"buckets": 13}, {"buckets": True}, {"start_utc": "1970-01-01T00:00:11Z"},
                     {"start_utc": "1970-01-01T00:00:00"}):
            with self.subTest(args=args), self.assertRaises(ValueError):
                self.query(**args)


if __name__ == "__main__":
    unittest.main()
