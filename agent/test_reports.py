import copy
import json
from types import SimpleNamespace
import unittest

from reports import parse_report, render_report


class ReportTests(unittest.TestCase):
    def setUp(self):
        def span(index, operation, tags, error=None, trace="failed"):
            return {"traceID": trace, "spanID": str(index), "service_name": "catalog",
                    "operationName": operation, "startTime": 10000000 + index * 1000,
                    "duration": 2000 if error else 200,
                    "references": [{"refType": "CHILD_OF", "spanID": "parent"}],
                    "tags": [{"key": key, "value": value} for key, value in tags.items()],
                    "logs": ([{"timestamp": 10000000 + index * 1000,
                               "fields": [{"key": "exception.message", "value": error}]}] if error else [])}
        self.evidence = SimpleNamespace(rows={
            "logs.json": [{"timestamp_unix_ns": "10000000000", "labels": {"service_name": "catalog"},
                           "line": json.dumps({"event": "dependency.failed", "dependency.name": "redis-cache",
                                               "fallback": True})}],
            "metrics.json": [],
            "traces.json": [
                span(0, "cache.get", {"dependency.name": "redis-cache", "error": True}, "EOF"),
                span(1, "cache.set", {"dependency.name": "redis-cache", "error": True}, "connect timeout"),
                span(2, "HTTP GET /search", {"http.route": "/search", "http.response.status_code": 200}, trace="healthy"),
                span(3, "HTTP GET /search", {"http.route": "/search", "http.response.status_code": 500, "error": True}),
                span(4, "database.lookup", {"db.system.name": "mongodb", "dependency.name": "mongodb-catalog"}),
            ],
        })
        self.seen = {file: set(range(len(rows))) for file, rows in self.evidence.rows.items()}
        self.report = {"incident": "yes", "component": "redis-cache", "mechanism": "connectivity_failure",
                       "confidence": "medium", "uncertainty": "The reason for loss of connectivity is unknown.",
                       "evidence": [{"file": "traces.json", "index": 0}, {"file": "traces.json", "index": 2}]}

    def test_facts_keep_get_eof_set_timeout_and_http_outcomes_on_their_own_records(self):
        before = copy.deepcopy(self.evidence.rows)
        report = parse_report(json.dumps(self.report), self.evidence, self.seen)
        markdown, rows = render_report(report, self.evidence, self.seen)
        facts = {(row["file"], row["index"]): row["facts"] for row in rows}
        self.assertEqual(facts["traces.json", 0]["operation"], "cache.get")
        self.assertEqual(facts["traces.json", 0]["exceptions"], ["EOF"])
        self.assertEqual(facts["traces.json", 1]["operation"], "cache.set")
        self.assertEqual(facts["traces.json", 1]["exceptions"], ["connect timeout"])
        self.assertEqual(facts["traces.json", 2]["http.response.status_code"], 200)
        self.assertEqual(facts["traces.json", 3]["http.response.status_code"], 500)
        self.assertTrue(facts["logs.json", 0]["fallback"])
        self.assertEqual(facts["traces.json", 4]["db.system.name"], "mongodb")
        self.assertEqual(facts["traces.json", 4]["duration_ms"], 0.2)
        self.assertIn("redis-cache", markdown)
        self.assertEqual(self.evidence.rows, before)

    def test_unknown_components_uninspected_records_and_invalid_json_are_rejected(self):
        for override in ({"component": "invented-component"},
                         {"evidence": [{"file": "traces.json", "index": 99}]},
                         {"evidence": [{"file": ["traces.json"], "index": 0}]},
                         {"incident": "no"}):
            with self.subTest(override=override), self.assertRaises(ValueError):
                parse_report(json.dumps({**self.report, **override}), self.evidence, self.seen)
        with self.assertRaises(ValueError):
            parse_report("Invented Markdown diagnosis", self.evidence, self.seen)

    def test_healthy_empty_evidence_can_remain_unresolved_without_forcing_a_cause(self):
        evidence = SimpleNamespace(rows={file: [] for file in self.evidence.rows})
        seen = {file: set() for file in evidence.rows}
        candidate = {**self.report, "incident": "no", "component": None, "mechanism": "unknown", "evidence": []}
        report = parse_report(json.dumps(candidate), evidence, seen)
        markdown, rows = render_report(report, evidence, seen)
        self.assertEqual(rows, [])
        self.assertIn("unresolved", markdown)


if __name__ == "__main__":
    unittest.main()
