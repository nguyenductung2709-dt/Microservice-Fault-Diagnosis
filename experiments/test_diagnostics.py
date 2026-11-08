import copy
import json
import unittest

from diagnostics import diagnostic_checks, profile_observations


class DiagnosticChecksTests(unittest.TestCase):
    def setUp(self):
        self.profile = {phase: {"profile_lookups": 100, "cache_miss_fraction": .1,
                               "database_reads_per_lookup": .6,
                               "database_read_duration": {"count": 60, "mean_ms": 5, "p95_ms": 8}}
                        for phase in ("baseline", "incident", "recovery")}
        self.http = {route: {phase: {"requests": 100, "success_rate": 1,
                                    "mean_ms": 10, "p95_ms": 25}
                            for phase in self.profile} for route in ("/hotels", "/restaurants")}
        self.http["/hotels"]["incident"].update(mean_ms=60, p95_ms=150)

    def check(self, scenario, available=True):
        return diagnostic_checks(scenario, self.profile, self.http, available)

    def test_churn_requires_database_work_amplification(self):
        during = self.profile["incident"]
        during.update(cache_miss_fraction=.8, database_reads_per_lookup=4.8)
        self.assertTrue(all(self.check("profile-cache-churn").values()))
        during["database_reads_per_lookup"] = .6
        self.assertFalse(self.check("profile-cache-churn")["database_work_amplification"])

    def test_database_case_requires_slower_reads_without_miss_amplification(self):
        self.profile["incident"]["database_read_duration"].update(mean_ms=100, p95_ms=200)
        self.assertTrue(all(self.check("profile-db-latency").values()))
        self.profile["incident"]["cache_miss_fraction"] = .8
        self.assertFalse(self.check("profile-db-latency")["no_cache_miss_amplification"])

    def test_pressure_without_user_impact_or_recovery_is_rejected(self):
        self.profile["incident"].update(cache_miss_fraction=.8, database_reads_per_lookup=4.8)
        self.http["/hotels"]["incident"] = copy.deepcopy(self.http["/hotels"]["baseline"])
        self.assertFalse(self.check("profile-cache-churn")["hotel_latency_increased"])
        self.http["/hotels"]["incident"].update(mean_ms=60, p95_ms=150)
        self.http["/hotels"]["recovery"].update(mean_ms=60, p95_ms=150)
        self.assertFalse(self.check("profile-cache-churn")["hotel_latency_recovers"])

    def test_tail_latency_can_degrade_while_bulk_latency_stays_normal(self):
        self.http["/hotels"]["incident"].update(mean_ms=10, p95_ms=25, p99_ms=200)
        self.http["/hotels"]["baseline"]["p99_ms"] = 30
        self.assertTrue(self.check("profile-db-latency")["hotel_latency_increased"])
        self.http["/hotels"]["recovery"]["p99_ms"] = 40
        self.assertTrue(self.check("profile-db-latency")["hotel_latency_recovers"])
        self.http["/hotels"]["recovery"]["p99_ms"] = 160
        self.assertFalse(self.check("profile-db-latency")["hotel_latency_recovers"])
        self.http["/hotels"]["incident"]["requests"] = 20
        self.assertFalse(self.check("profile-db-latency")["hotel_latency_increased"])

    def test_missing_evidence_and_outage_do_not_pass(self):
        self.profile["incident"].update(cache_miss_fraction=None, database_reads_per_lookup=None)
        self.profile["baseline"]["database_read_duration"]["count"] = 0
        checks = self.check("profile-cache-churn", available=False)
        for name in ("profile_evidence_sufficient", "cache_miss_amplification",
                     "database_work_amplification", "incident_targets_available"):
            self.assertFalse(checks[name])

    def test_measurements_are_derived_from_correlated_exported_records(self):
        phases = {"baseline": {"start_unix_ns": 0, "end_unix_ns": 10**9},
                  "incident": {"start_unix_ns": 10**9, "end_unix_ns": 2 * 10**9}}
        def log(stamp, trace_id, misses):
            return {"timestamp_unix_ns": stamp, "line": json.dumps({
                "event": "profile.lookup.completed", "trace_id": trace_id,
                "requested_hotel_count": 6, "cache_miss_hotel_count": misses})}
        traces = [{"traceID": "observed", "processes": {"p": {"serviceName": "profile"}},
                   "spans": [{"operationName": "mongo_profile", "processID": "p",
                              "startTime": 1000000, "duration": 12000}]}]
        observations = profile_observations(phases, [log(0, "observed", 0), log(10**9, "observed", 3),
                                                    log(10**9, "unexported-background", 6)], traces)
        self.assertEqual(observations["baseline"]["cache_miss_fraction"], 0)
        self.assertEqual(observations["incident"]["profile_lookups"], 1)
        self.assertEqual(observations["incident"]["cache_miss_fraction"], .5)
        self.assertEqual(observations["incident"]["database_reads_per_lookup"], 1)
        self.assertEqual(observations["incident"]["database_read_duration"]["mean_ms"], 12)


if __name__ == "__main__":
    unittest.main()
