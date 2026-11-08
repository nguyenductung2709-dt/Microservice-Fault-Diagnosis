import gzip
import json
from pathlib import Path
import tempfile
import unittest

from agent import diagnose, validate_citations
from evidence import Evidence, FILES


class FakeClient:
    model = "test-model"
    context = 32768
    def __init__(self, replies):
        self.replies = iter(replies)
        self.usage = []
        self.requests = []
    def chat(self, messages, tools):
        self.requests.append(json.loads(json.dumps({"messages": messages, "tools": tools})))
        response = next(self.replies)
        if isinstance(response, Exception):
            raise response
        return response


def call(name="read_evidence", **arguments):
    return {"role": "assistant", "content": "", "tool_calls": [
        {"function": {"name": name, "arguments": arguments}}]}


class AgentTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.bundle = self.root / "agent_input"
        self.bundle.mkdir()
        self.output = self.root / "diagnosis"
        (self.bundle / "prompt.md").write_text("Investigate 1970-01-01T00:00:00Z through 1970-01-01T00:00:10Z")
        self.data = {
            "metrics.json": {"response": {"status": "success", "data": {"result": [
                {"metric": {"__name__": "up", "service_name": "profile"}, "values": [[0, "1"], [10, "1"]]}]}}},
            "logs.json": {"complete": True, "entries": [
                {"timestamp_unix_ns": "5000000000", "line": json.dumps({"service.name": "profile",
                    "event": "profile.lookup.completed", "trace_id": "t", "cache_miss_hotel_count": 1,
                    "requested_hotel_count": 1, "duration_ms": 200})}]},
            "traces.json": {"data": [{"traceID": "t", "processes": {"p": {"serviceName": "profile"}},
                "spans": [{"spanID": "s", "processID": "p", "operationName": "mongo_profile",
                           "startTime": 5000000, "duration": 200000, "tags": []}]}]},
        }
        for name, value in self.data.items():
            (self.bundle / name).write_text(json.dumps(value))
        (self.root / "control").mkdir()
        (self.root / "control/ground_truth.json").write_text('{"secret":"hidden cause"}')

    def test_plain_and_compressed_evidence_have_same_records_and_indices(self):
        before = Evidence(self.bundle)
        for name in FILES:
            with gzip.open(self.bundle / (name + ".gz"), "wt") as handle:
                json.dump(self.data[name], handle)
            (self.bundle / name).unlink()
        after = Evidence(self.bundle)
        self.assertEqual(before.rows, after.rows)
        self.assertEqual(after.read("logs.json", ["service:profile"], 0, 3)["records"][0]["index"], 0)
        self.assertNotIn("hidden cause", json.dumps(after.inventory))

    def test_control_paths_and_symlinks_are_rejected(self):
        evidence = Evidence(self.bundle)
        with self.assertRaises(ValueError):
            evidence.read("../control/ground_truth.json", [], 0, 3)
        (self.bundle / "logs.json").unlink()
        (self.bundle / "logs.json").symlink_to(self.root / "control/ground_truth.json")
        with self.assertRaises(ValueError):
            Evidence(self.bundle)

    def test_trace_graph_does_not_replace_inspecting_paged_originals(self):
        result = Evidence(self.bundle).read_trace("t", 0, 3)
        self.assertEqual(result["graph"][0]["duration_ms"], 200)
        self.assertEqual(result["records"][0]["record"]["spanID"], "s")

    def test_native_tool_loop_saves_audit_and_cited_report(self):
        client = FakeClient([call(file="logs.json", contains=["service:profile"], offset=0, limit=3),
                             {"role": "assistant", "content": "Observed slow profile lookup [logs.json:0]. Cause unresolved."}])
        report = diagnose(client, Evidence(self.bundle), self.output)
        self.assertTrue(report.exists())
        metadata = json.loads((self.output / "metadata.json").read_text())
        self.assertEqual(metadata["status"], "completed")
        self.assertEqual(metadata["inspected_records"]["logs.json"], [0])
        self.assertEqual(client.requests[1]["messages"][-1]["role"], "tool")

    def test_aggregate_pointers_are_not_inspected_citations(self):
        client = FakeClient([call("summarize_evidence", file="logs.json", service="profile",
                                 operation="profile.lookup.completed", start_utc="1970-01-01T00:00:00Z",
                                 end_utc="1970-01-01T00:00:10Z", buckets=2),
                             {"role": "assistant", "content": "Slow [logs.json:0]"}])
        with self.assertRaisesRegex(ValueError, "Uninspected"):
            diagnose(client, Evidence(self.bundle), self.output)
        self.assertFalse((self.output / "diagnosis.md").exists())
        self.assertTrue((self.output / "transcript.json").exists())

    def test_no_automatic_queries_are_added_after_empty_model_reply(self):
        client = FakeClient([{"role": "assistant", "content": ""}])
        with self.assertRaisesRegex(RuntimeError, "no answer"):
            diagnose(client, Evidence(self.bundle), self.output)
        self.assertEqual(len(client.requests), 1)
        transcript = json.loads((self.output / "transcript.json").read_text())
        self.assertFalse(any(item["role"] == "tool" for item in transcript))

    def test_final_turn_has_no_tools_and_unknown_tools_receive_errors(self):
        client = FakeClient([call("shell", command="read secret"), {"role": "assistant", "content": "No evidence"}])
        with self.assertRaises(ValueError):
            diagnose(client, Evidence(self.bundle), self.output, max_turns=2)
        self.assertEqual(client.requests[-1]["tools"], [])
        self.assertIn("Unknown tool", client.requests[-1]["messages"][-2]["content"])

    def test_citations_require_exact_inspected_indices(self):
        seen = {name: set() for name in FILES}
        seen["logs.json"].add(0)
        validate_citations("Evidence [logs.json:0]", seen)
        for text in ("No citations", "[logs.json:0-2]", "[logs.json:1]", "[ground_truth.json:0]"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                validate_citations(text, seen)

    def test_page_budget_preserves_whole_records_and_next_offset(self):
        evidence = Evidence(self.bundle, page_chars=1)
        evidence.rows["logs.json"] *= 2
        evidence.searchable["logs.json"] *= 2
        first = evidence.read("logs.json", [], 0, 20)
        self.assertEqual(len(first["records"]), 1)
        self.assertEqual(first["next_offset"], 1)
        self.assertEqual(evidence.read("logs.json", [], 1, 20)["records"][0]["index"], 1)
