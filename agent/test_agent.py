import contextlib
import copy
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from agent import Evidence, FILES, diagnosis_gaps, diagnose, main
from llm import OpenAIProvider


def tool_call(file, call_id=None, **overrides):
    arguments = {"file": file, "contains": [], "offset": 0, "limit": 5, **overrides}
    return {"type": "function_call", "name": "read_evidence", "call_id": call_id or file,
            "arguments": json.dumps(arguments)}


def message(text, citations=True):
    if citations:
        text += " [metrics.json:0] [logs.json:0] [traces.json:0]"
    return {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": text}]}


class FakeClient:
    settings = {"provider": "openai"}

    def __init__(self, outputs):
        self.outputs = iter(outputs)
        self.requests = []
        self.responses = self

    def generate_response(self, model, history, tools, final_turn):
        return OpenAIProvider(self).generate_response(model, history, tools, final_turn)

    def create(self, **kwargs):
        self.requests.append(copy.deepcopy(kwargs))
        output = next(self.outputs)
        if isinstance(output, Exception):
            raise output

        class Response:
            def model_dump(self, **_kwargs):
                return {"id": "test-response", "model": "test-model", "status": "completed",
                        "usage": {"input_tokens": 100, "output_tokens": 50}, "output": output}
        return Response()


class AgentTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.bundle = self.root / "private-scenario-name" / "agent_input"
        self.bundle.mkdir(parents=True)
        self.output = self.root / "result"
        self.payloads = {
            "metrics.json": {"response": {"status": "success", "data": {"result": [
                {"metric": {"__name__": "up", "service_name": "search"}, "values": [[10, "1"], [20, "1"]]},
                {"metric": {"__name__": "up", "service_name": "rate"}, "values": [[10, "1"], [20, "0"]]},
            ]}}},
            "logs.json": {"complete": True, "entries": [
                {"timestamp_unix_ns": "20000000000", "labels": {"service_name": "search"},
                 "line": '{"event":"rpc.failed","level":"error"}'},
            ]},
            "traces.json": {"missing_trace_ids": ["missing-id"], "data": [
                {"traceID": "trace-id", "processes": {"p1": {"serviceName": "search"}},
                 "warnings": ["partial trace"], "spans": [
                     {"spanID": "span-id", "processID": "p1", "operationName": "rate.lookup",
                      "startTime": 20000000, "duration": 3000000,
                      "references": [{"refType": "CHILD_OF", "spanID": "parent-id"}],
                      "tags": [{"key": "error", "value": True}]},
                 ]},
            ]},
        }
        (self.bundle / "prompt.md").write_text("Investigate errors around 1970-01-01T00:00:20Z.")
        self.write_payloads()
        control = self.bundle.parent / "control"
        control.mkdir()
        (control / "ground_truth.json").write_text('{"secret":"private-ground-truth"}')

    def write_payloads(self):
        for name, payload in self.payloads.items():
            (self.bundle / name).write_text(json.dumps(payload))

    def all_calls(self):
        return [tool_call(file) for file in FILES[1:]]

    def test_filtering_pagination_and_citations_preserve_original_records(self):
        evidence = Evidence(self.bundle)
        page = evidence.read("metrics.json", ["UP"], 0, 1)
        self.assertEqual(page["total_matches"], 2)
        self.assertEqual(page["next_offset"], 1)
        second = evidence.read("metrics.json", ["up"], page["next_offset"], 1)
        self.assertIsNone(second["next_offset"])
        self.assertEqual(second["records"][0]["index"], 1)
        self.assertEqual(second["records"][0]["record"], self.payloads["metrics.json"]["response"]["data"]["result"][1])
        narrowed = evidence.read("metrics.json", ["up", "rate"], 0, 5)
        self.assertEqual(narrowed["records"], second["records"])
        span = evidence.read("traces.json", ["trace-id", "search"], 0, 5)["records"][0]["record"]
        self.assertEqual(span["service_name"], "search")
        self.assertEqual(span["references"][0]["spanID"], "parent-id")
        self.assertEqual(span["startTime"], 20000000)
        self.assertEqual(evidence.inventory["missing_trace_ids"], ["missing-id"])
        self.assertEqual(evidence.inventory["trace_warnings"][0]["warnings"], ["partial trace"])

    def test_structured_filters_match_fields_without_changing_literal_search(self):
        evidence = Evidence(self.bundle)
        self.assertEqual(evidence.read("logs.json", ["service:search", "level:error", "event:rpc.failed"], 0, 3)
                         ["total_matches"], 1)
        self.assertEqual(evidence.read("metrics.json", ["__name__:up", "service_name:rate"], 0, 3)
                         ["records"][0]["index"], 1)
        self.assertEqual(evidence.read("traces.json", ["service:search", "trace_id:trace-id"], 0, 3)
                         ["total_matches"], 1)
        self.assertEqual(evidence.read("logs.json", ["service:rate", "level:error"], 0, 3)["total_matches"], 0)
        self.assertEqual(evidence.read("logs.json", ["RPC.FAILED"], 0, 3)["total_matches"], 1)

    def test_only_one_trace_view_per_turn_is_delivered_and_more_can_be_requested_later(self):
        trace = {"type": "function_call", "name": "read_trace", "call_id": "trace-1",
                 "arguments": json.dumps({"trace_id": "trace-id", "offset": 0, "limit": 3})}
        client = FakeClient([[*self.all_calls(), trace, {**trace, "call_id": "trace-2"}],
                             [{**trace, "call_id": "trace-3"}], [message("Supported.")]])
        diagnose(client, Evidence(self.bundle), "test-model", self.output)
        blocked = json.loads(client.requests[1]["input"][-1]["output"])
        self.assertIn("One trace view per turn", blocked["error"])
        later = json.loads(client.requests[2]["input"][-1]["output"])
        self.assertEqual(later["trace_id"], "trace-id")
        self.assertTrue(later["graph"])

    def test_character_budget_pages_do_not_drop_large_records(self):
        evidence = Evidence(self.bundle)
        with patch("agent.PAGE_CHARS", 1):
            first = evidence.read("metrics.json", [], 0, 20)
            second = evidence.read("metrics.json", [], first["next_offset"], 20)
        self.assertEqual(len(first["records"]), 1)
        self.assertEqual(first["next_offset"], 1)
        self.assertEqual(second["records"][0]["index"], 1)
        self.assertIsNone(second["next_offset"])

    def test_empty_and_search_distinguishes_missing_matches_from_empty_export(self):
        evidence = Evidence(self.bundle)
        empty = evidence.read("metrics.json", ["search", "rate"], 0, 3)
        self.assertEqual(empty["total_matches"], 0)
        self.assertEqual(empty["records"], [])
        self.assertIn("AND matching", empty["hint"])
        self.assertEqual(len(evidence.read("metrics.json", [], 0, 3)["records"]), 2)
        evidence.rows["logs.json"] = []
        evidence.searchable["logs.json"] = []
        self.assertNotIn("hint", evidence.read("logs.json", [], 0, 3))

    def test_overview_discovers_warning_dependencies_without_scenario_labels(self):
        self.payloads["logs.json"]["entries"] = [
            {"timestamp_unix_ns": "10000000000", "labels": {"service_name": "catalog"},
             "line": json.dumps({"level": "info", "event": "lookup.completed"})},
            *[{"timestamp_unix_ns": str(stamp), "labels": {"service_name": "catalog"},
               "line": json.dumps({"level": "warn", "event": "dependency.failed",
                                   "dependency.name": "redis-cache", "trace_id": "trace-id", "fallback": True})}
              for stamp in (20000000000, 30000000000)],
        ]
        self.write_payloads()
        overview = Evidence(self.bundle).overview()
        group = overview["failure_log_groups"][0]
        self.assertEqual(group["service"], "catalog")
        self.assertEqual(group["dependency"], "redis-cache")
        self.assertEqual(group["count"], 2)
        self.assertEqual((group["first_index"], group["last_index"]), (1, 2))
        self.assertEqual(group["example_trace_id"], "trace-id")
        self.assertNotIn("private-ground-truth", json.dumps(overview))
        self.assertEqual(overview["metric_candidates"][0]["index"], 1)

    def test_trace_graph_preserves_relationships_errors_and_paging(self):
        spans = self.payloads["traces.json"]["data"][0]["spans"]
        spans.append({"spanID": "child-id", "processID": "p1", "operationName": "cache.get",
                      "startTime": 20000001, "duration": 500,
                      "references": [{"refType": "CHILD_OF", "spanID": "span-id"}],
                      "tags": [{"key": "dependency.name", "value": "redis-cache"},
                               {"key": "error", "value": True}]})
        self.write_payloads()
        evidence = Evidence(self.bundle, page_chars=1)
        page = evidence.read_trace("trace-id", 0, 20)
        self.assertEqual(page["total_matches"], 2)
        self.assertEqual(page["returned_records"], 1)
        self.assertEqual(page["next_offset"], 1)
        self.assertEqual(len(page["graph"]), 2)
        child = page["graph"][1]
        self.assertEqual(child["index"], 1)
        self.assertEqual(child["references"][0]["spanID"], "span-id")
        self.assertEqual(child["tags"], {"dependency.name": "redis-cache", "error": True})
        self.assertEqual(evidence.read_trace("trace-id", 1, 20)["records"][0]["record"],
                         evidence.rows["traces.json"][1])
        self.assertEqual(evidence.read_trace("trace", 0, 20)["total_matches"], 0)
        with self.assertRaises(ValueError):
            evidence.read_trace("trace-id", -1, 20)

    def test_diagnosis_requires_failure_followup_and_rejects_unseen_citations(self):
        self.payloads["logs.json"]["entries"].append({
            "line": json.dumps({"level": "warn", "event": "dependency.failed", "trace_id": "trace-id"}),
        })
        self.write_payloads()
        evidence = Evidence(self.bundle)
        seen = {file: {0} for file in FILES[1:]}
        # A failure log without a trace ID was inspected, but another inspected
        # failure with a trace ID must be correlated before claiming a cause.
        seen["logs.json"].add(1)
        gaps = diagnosis_gaps(evidence, seen, "Cache failed [logs.json:1] [traces.json:99].")
        self.assertTrue(any("Follow a failure log" in gap for gap in gaps))
        self.assertTrue(any("Uninspected" in gap for gap in gaps))
        self.assertTrue(any("metric candidate" in gap for gap in gaps))
        seen["metrics.json"].add(1)
        self.assertEqual(diagnosis_gaps(evidence, seen, "Cache failed [logs.json:1] [traces.json:0].", {"trace-id"}), [])
        self.assertTrue(diagnosis_gaps(evidence, seen, "logs.json indices 0-2", {"trace-id"}))

    def test_warning_failure_cannot_be_skipped_by_reading_a_healthy_log(self):
        self.payloads["logs.json"]["entries"].insert(0, {"line": '{"level":"info","event":"ok"}'})
        self.write_payloads()
        gaps = diagnosis_gaps(Evidence(self.bundle), {file: {0} for file in FILES[1:]}, "Healthy [logs.json:0].")
        self.assertTrue(any("original failure log" in gap for gap in gaps))

    def test_successful_fallback_trace_does_not_replace_failed_request_correlation(self):
        self.payloads["logs.json"]["entries"] = [
            {"line": json.dumps({"event": "dependency.failed", "level": "warn", "trace_id": "trace-id"})},
            {"line": json.dumps({"event": "http.request.completed", "level": "error",
                                 "http.response.status_code": 500, "trace_id": "failed-request"})},
        ]
        trace = copy.deepcopy(self.payloads["traces.json"]["data"][0])
        trace["traceID"] = "failed-request"
        trace["spans"][0]["tags"] += [
            {"key": "http.route", "value": "/search"},
            {"key": "http.response.status_code", "value": 500},
        ]
        self.payloads["traces.json"]["data"].append(trace)
        self.write_payloads()
        evidence = Evidence(self.bundle)
        seen = {file: {0} for file in FILES[1:]}
        gaps = diagnosis_gaps(evidence, seen, None, {"trace-id"})
        self.assertTrue(any("failed-request log" in gap for gap in gaps))
        seen["logs.json"].add(1)
        gaps = diagnosis_gaps(evidence, seen, None, {"trace-id"})
        self.assertTrue(any("successful fallback trace alone" in gap for gap in gaps))
        seen["traces.json"].add(1)
        seen["metrics.json"].add(1)
        self.assertEqual(diagnosis_gaps(evidence, seen, "Failure [logs.json:1] [traces.json:1].",
                                        {"trace-id", "failed-request"}), [])
        outcome = evidence.read_trace("failed-request", 0, 3)["http_outcomes"][0]
        self.assertEqual(outcome["status_code"], 500)
        self.assertEqual(outcome["duration_ms"], 3000)
        self.assertEqual(evidence.overview()["failure_log_groups"][0]["level"], "error")

    def test_trace_summary_separates_error_services_from_other_participants(self):
        trace = self.payloads["traces.json"]["data"][0]
        trace["processes"]["p2"] = {"serviceName": "catalog"}
        trace["spans"].append({"spanID": "healthy-span", "processID": "p2", "operationName": "cache.get",
                               "startTime": 20000001, "duration": 1500,
                               "references": [{"refType": "CHILD_OF", "spanID": "span-id"}],
                               "tags": [{"key": "dependency.name", "value": "redis-cache"}]})
        self.write_payloads()
        result = Evidence(self.bundle).read_trace("trace-id", 0, 3)
        self.assertEqual(result["service_observations"]["search"]["error_indices"], [0])
        self.assertEqual(result["service_observations"]["catalog"]["error_indices"], [])
        self.assertEqual(result["dependency_observations"]["redis-cache"]["error_indices"], [])
        self.assertEqual(result["dependency_observations"]["redis-cache"]["duration_ms"], [1.5])

    def test_observed_fallback_and_exact_errors_require_faithful_claims(self):
        self.payloads["logs.json"]["entries"][0]["line"] = json.dumps({
            "level": "warn", "event": "dependency.failed", "fallback": True,
        })
        self.payloads["traces.json"]["data"][0]["spans"][0]["logs"] = [{
            "timestamp": 20000000, "fields": [{"key": "exception.message", "value": "EOF"}],
        }]
        self.write_payloads()
        evidence = Evidence(self.bundle)
        seen = {"logs.json": {0}, "traces.json": {0}, "metrics.json": {0, 1}}
        bad = "It may have attempted a fallback [logs.json:0]. EOF [logs.json:0]."
        gaps = diagnosis_gaps(evidence, seen, bad)
        self.assertTrue(any("fallback:true" in gap for gap in gaps))
        self.assertTrue(any("exact error" in gap for gap in gaps))
        self.assertTrue(any("fallback:true" in gap for gap in
                            diagnosis_gaps(evidence, seen, "No evidence of fallback [logs.json:0].")))
        good = "Fallback was attempted [logs.json:0]. Its overall outcome is unknown. EOF [traces.json:0]."
        self.assertEqual(diagnosis_gaps(evidence, seen, good), [])

    def test_fallback_failure_records_must_be_inspected_in_addition_to_request_errors(self):
        self.payloads["logs.json"]["entries"] = [
            {"line": '{"level":"error","event":"http.request.completed","status_code":500}'},
            {"line": '{"level":"warn","event":"dependency.failed","fallback":true}'},
        ]
        self.write_payloads()
        evidence = Evidence(self.bundle)
        seen = {"logs.json": {0}, "metrics.json": {0, 1}, "traces.json": {0}}
        self.assertTrue(any("fallback_example_index" in gap for gap in
                            diagnosis_gaps(evidence, seen, None)))
        group = next(group for group in evidence.overview()["failure_log_groups"]
                     if group["fallback_example_index"] is not None)
        self.assertEqual(group["fallback_example_index"], 1)
        seen["logs.json"].add(1)
        self.assertEqual(diagnosis_gaps(evidence, seen, "Fallback observed [logs.json:1]."), [])

    def test_healthy_observations_do_not_force_failure_or_root_cause(self):
        self.payloads["logs.json"]["entries"][0]["line"] = '{"level":"info","event":"lookup.completed"}'
        self.payloads["metrics.json"]["response"]["data"]["result"][1]["values"][-1][1] = "1"
        self.payloads["traces.json"]["data"][0]["spans"][0]["tags"] = []
        self.write_payloads()
        evidence = Evidence(self.bundle)
        self.assertEqual(evidence.overview()["failure_log_groups"], [])
        self.assertEqual(evidence.overview()["metric_candidates"], [])
        client = FakeClient([self.all_calls(), [message("No supported incident in the inspected workload.")]])
        result = diagnose(client, evidence, "test-model", self.output)
        self.assertIn("No supported incident", result)

    def test_invalid_citations_get_repair_turn_before_report_is_published(self):
        client = FakeClient([self.all_calls(),
                             [message("Unsupported [logs.json:999].")],
                             [message("Corrected diagnosis.")]])
        result = diagnose(client, Evidence(self.bundle), "test-model", self.output)
        self.assertIn("Corrected", result)
        self.assertNotIn("999", result)
        self.assertTrue(any("Uninspected" in item.get("content", "")
                            for item in client.requests[2]["input"] if item.get("role") == "user"))
        metadata = json.loads((self.output / "metadata.json").read_text())
        self.assertEqual(len(metadata["rejected_diagnoses"]), 1)
        self.assertEqual(metadata["inspected_records"]["logs.json"], [0])

    def test_empty_model_reply_is_retried_within_budget_without_publishing_it(self):
        client = FakeClient([self.all_calls(), [], [message("Recovered diagnosis.")]])
        result = diagnose(client, Evidence(self.bundle), "test-model", self.output, max_turns=3)
        self.assertIn("Recovered diagnosis", result)
        self.assertTrue(any("no usable text" in item.get("content", "")
                            for item in client.requests[2]["input"] if item.get("role") == "user"))
        metadata = json.loads((self.output / "metadata.json").read_text())
        self.assertEqual(len(metadata["responses"]), 3)
        self.assertEqual(len(metadata["rejected_diagnoses"]), 1)

    def test_unusable_tool_replies_recover_observations_without_control_access(self):
        final = message("Rate unavailable [metrics.json:1] [logs.json:0] [traces.json:0].", citations=False)
        client = FakeClient([[], [], [], [final]])
        result = diagnose(client, Evidence(self.bundle), "test-model", self.output, max_turns=6)
        self.assertIn("Rate unavailable", result)
        self.assertEqual(len(client.requests), 4)
        self.assertEqual(client.requests[-1]["tool_choice"], "none")
        metadata = json.loads((self.output / "metadata.json").read_text())
        self.assertEqual(len(metadata["recovery_actions"]), 3)
        self.assertEqual(metadata["inspected_records"], {
            "metrics.json": [1], "logs.json": [0], "traces.json": [0],
        })
        self.assertNotIn("private-ground-truth", json.dumps(client.requests))
        transcript = json.loads((self.output / "transcript.json").read_text())
        self.assertEqual(len([item for item in transcript
                              if item.get("type") == "function_call" and item["call_id"].startswith("recovery-")]), 3)

    def test_repeated_empty_queries_are_blocked_and_native_trace_tool_is_available(self):
        empty = tool_call("logs.json", "empty-1", contains=["not-present"])
        repeated = {**empty, "call_id": "empty-2"}
        trace = {"type": "function_call", "name": "read_trace", "call_id": "trace-call",
                 "arguments": json.dumps({"trace_id": "trace-id", "offset": 0, "limit": 3})}
        client = FakeClient([[empty], [repeated], [*self.all_calls(), trace], [message("Supported diagnosis.")]])
        diagnose(client, Evidence(self.bundle), "test-model", self.output)
        error = json.loads(client.requests[2]["input"][-1]["output"])["error"]
        self.assertIn("Repeated empty query blocked", error)
        trace_result = json.loads(client.requests[3]["input"][-1]["output"])
        self.assertEqual(trace_result["graph"][0]["spanID"], "span-id")

    def test_model_has_no_file_path_or_control_access(self):
        evidence = Evidence(self.bundle)
        for name in ("../control/ground_truth.json", "prompt.md", "/etc/passwd"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                evidence.read(name, [], 0, 1)
        original = Path.read_bytes

        def allow_only_inputs(path):
            self.assertEqual(path.parent, self.bundle.resolve())
            self.assertIn(path.name, FILES)
            return original(path)

        with patch.object(Path, "read_bytes", allow_only_inputs):
            evidence = Evidence(self.bundle)
        client = FakeClient([self.all_calls(), [message("Evidence supports rate unavailability.")]])
        diagnose(client, evidence, "test-model", self.output)
        serialized = json.dumps(client.requests)
        self.assertNotIn("private-ground-truth", serialized)
        self.assertNotIn("private-scenario-name", serialized)
        self.assertFalse(client.requests[0]["store"])

    def test_symlink_missing_and_malformed_evidence_are_rejected(self):
        path = self.bundle / "logs.json"
        path.unlink()
        with self.assertRaisesRegex(ValueError, "Missing regular"):
            Evidence(self.bundle)
        path.symlink_to(self.bundle.parent / "control" / "ground_truth.json")
        with self.assertRaisesRegex(ValueError, "Missing regular"):
            Evidence(self.bundle)
        path.unlink()
        path.write_text("not JSON")
        with self.assertRaises(ValueError):
            Evidence(self.bundle)

    def test_tool_loop_preserves_reasoning_and_saves_auditable_outputs(self):
        reasoning = {"type": "reasoning", "id": "reasoning-id", "summary": [], "encrypted_content": "opaque"}
        client = FakeClient([[reasoning, *self.all_calls()], [message("No supported incident; confidence low.")]])
        result = diagnose(client, Evidence(self.bundle), "test-model", self.output)
        self.assertIn("No supported incident", result)
        self.assertIn(reasoning, client.requests[1]["input"])
        tool_outputs = [item for item in client.requests[1]["input"] if item.get("type") == "function_call_output"]
        self.assertEqual({item["call_id"] for item in tool_outputs}, set(FILES[1:]))
        metadata = json.loads((self.output / "metadata.json").read_text())
        self.assertEqual(metadata["status"], "completed")
        self.assertEqual(metadata["responses"][0]["usage"]["input_tokens"], 100)
        self.assertEqual(set(metadata["input_sha256"]), set(FILES))
        self.assertEqual((self.output / "diagnosis.md").read_text(), result + "\n")
        transcript = json.loads((self.output / "transcript.json").read_text())
        saved_tools = [item for item in transcript if item.get("type") == "function_call_output"]
        self.assertEqual(saved_tools, tool_outputs)
        self.assertEqual(json.loads(saved_tools[1]["output"])["records"][0]["record"],
                         self.payloads["logs.json"]["entries"][0])

    def test_invalid_tool_arguments_are_returned_to_model_without_reading_files(self):
        invalid = tool_call("../control/ground_truth.json", "invalid")
        client = FakeClient([[invalid], self.all_calls(), [message("Inconclusive.")]])
        diagnose(client, Evidence(self.bundle), "test-model", self.output)
        result = client.requests[1]["input"][-1]
        self.assertIn("error", json.loads(result["output"]))

    def test_verbose_shows_exchanges_and_repairs_without_changing_model_inputs(self):
        reasoning = {"type": "reasoning", "encrypted_content": "opaque-provider-data", "summary": []}
        outputs = [[reasoning, *self.all_calls()], [message("Unsupported [logs.json:999].")],
                   [message("Corrected verbose diagnosis.")]]
        quiet_client = FakeClient(copy.deepcopy(outputs))
        verbose_client = FakeClient(copy.deepcopy(outputs))
        quiet, verbose, stdout = io.StringIO(), io.StringIO(), io.StringIO()
        evidence = Evidence(self.bundle)
        with contextlib.redirect_stderr(quiet):
            quiet_result = diagnose(quiet_client, evidence, "test-model", self.output)
        verbose_output = self.root / "verbose-result"
        with contextlib.redirect_stderr(verbose), contextlib.redirect_stdout(stdout):
            verbose_result = diagnose(verbose_client, evidence, "test-model", verbose_output, verbose=True)
        text = verbose.getvalue()
        self.assertEqual(quiet_result, verbose_result)
        self.assertEqual(quiet_client.requests, verbose_client.requests)
        self.assertEqual(json.loads((self.output / "transcript.json").read_text()),
                         json.loads((verbose_output / "transcript.json").read_text()))
        self.assertEqual(stdout.getvalue(), "")
        self.assertNotIn("[Tool -> model", quiet.getvalue())
        self.assertIn("[Instructions]", text)
        self.assertIn("Investigate errors around", text)
        self.assertIn('"total_matches":', text)
        self.assertIn("[Report accepted]", text)
        self.assertEqual(text.count("Corrected verbose diagnosis."), 1)
        self.assertLess(text.index("[Model -> read_evidence"), text.index("[Tool -> model"))
        self.assertLess(text.index("[Tool -> model"), text.index("Unsupported [logs.json:999]"))
        self.assertLess(text.index("Unsupported [logs.json:999]"), text.index("Diagnosis not accepted"))
        self.assertLess(text.index("Diagnosis not accepted"), text.index("Corrected verbose diagnosis."))
        for hidden in ("opaque-provider-data", "private-ground-truth", "private-scenario-name"):
            self.assertNotIn(hidden, text)

    def test_verbose_displays_empty_reply_recovery_and_preserves_failed_audit(self):
        client = FakeClient([[], RuntimeError("offline server error")])
        console = io.StringIO()
        with contextlib.redirect_stderr(console), self.assertRaisesRegex(RuntimeError, "offline server error"):
            diagnose(client, Evidence(self.bundle), "test-model", self.output, max_turns=3, verbose=True)
        text = console.getvalue()
        self.assertIn("(empty response)", text)
        self.assertIn("[Agent recovery -> read_evidence [recovery-1]]", text)
        self.assertIn("[Tool -> model [recovery-1]]", text)
        self.assertIn("[Investigation failed]\noffline server error", text)
        self.assertFalse((self.output / "diagnosis.md").exists())
        self.assertTrue((self.output / "transcript.json").exists())

    def test_budget_forces_final_diagnosis_and_output_cannot_be_overwritten(self):
        client = FakeClient([self.all_calls(), [message("Inconclusive; limited evidence.")]])
        evidence = Evidence(self.bundle)
        diagnose(client, evidence, "test-model", self.output, max_turns=2)
        self.assertEqual(client.requests[-1]["tool_choice"], "none")
        with self.assertRaises(FileExistsError):
            diagnose(client, evidence, "test-model", self.output)
        self.assertEqual(len(client.requests), 2)

    def test_failure_keeps_audit_without_publishing_a_diagnosis(self):
        client = FakeClient([self.all_calls(), RuntimeError("API unavailable")])
        with self.assertRaisesRegex(RuntimeError, "API unavailable"):
            diagnose(client, Evidence(self.bundle), "test-model", self.output)
        self.assertFalse((self.output / "diagnosis.md").exists())
        self.assertTrue((self.output / "transcript.json").exists())
        metadata = json.loads((self.output / "metadata.json").read_text())
        self.assertEqual(metadata["status"], "failed")

    def test_final_text_without_inspecting_evidence_is_not_published(self):
        client = FakeClient([[message("Everything is fine.")], [message("Everything is fine.")]])
        with self.assertRaisesRegex(RuntimeError, "without reading"):
            diagnose(client, Evidence(self.bundle), "test-model", self.output, max_turns=2)
        self.assertFalse((self.output / "diagnosis.md").exists())

    def test_empty_exports_allow_an_inconclusive_diagnosis(self):
        self.payloads["metrics.json"]["response"]["data"]["result"] = []
        self.payloads["logs.json"]["entries"] = []
        self.payloads["traces.json"]["data"] = []
        self.write_payloads()
        client = FakeClient([self.all_calls(), [message("Inconclusive: no observations available.", citations=False)]])
        result = diagnose(client, Evidence(self.bundle), "test-model", self.output)
        self.assertIn("Inconclusive", result)

    def test_batch_continues_after_api_failure_and_isolates_conversations(self):
        import sys
        import types

        other = self.root / "second-case" / "agent_input"
        other.mkdir(parents=True)
        for name in FILES:
            (other / name).write_bytes((self.bundle / name).read_bytes())
        client = FakeClient([RuntimeError("API unavailable"), self.all_calls(), [message("Inconclusive.")]])
        module = types.ModuleType("openai")
        module.OpenAI = lambda **_kwargs: client
        results = self.root / "results"
        with patch.dict(sys.modules, {"openai": module}), \
             patch.dict("os.environ", {"OPENAI_API_KEY": "offline-test"}), \
             contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            status = main([str(self.root), "--all", "--output", str(results), "--provider", "openai"])
        self.assertEqual(status, 1)
        self.assertEqual(json.loads((results / self.bundle.parent.name / "metadata.json").read_text())["status"], "failed")
        self.assertTrue((results / "second-case" / "diagnosis.md").exists())
        # The second case starts with just its own instructions and evidence report.
        self.assertEqual([item["role"] for item in client.requests[1]["input"]], ["developer", "user"])

    def test_dry_run_batch_requires_no_sdk_or_key_and_detects_incomplete_bundles(self):
        with patch.dict("os.environ", {}, clear=True), contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(main([str(self.root), "--all", "--dry-run"]), 0)
        self.assertEqual(json.loads(output.getvalue())["record_counts"]["traces.json"], 1)
        self.assertFalse((self.bundle.parent / "diagnoses").exists())
        (self.root / "broken" / "agent_input").mkdir(parents=True)
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(main([str(self.root), "--all", "--dry-run"]), 1)

    def test_default_local_model_reads_all_evidence_and_writes_diagnosis(self):
        calls = [{"function": {"name": "read_evidence", "arguments": {
            "file": file, "contains": [], "offset": 0, "limit": 3,
        }}} for file in FILES[1:]]
        replies = [
            {"role": "assistant", "content": "", "tool_calls": calls},
            {"role": "assistant", "content": json.dumps({
                "incident": "yes", "component": "rate", "mechanism": "unresponsive_dependency",
                "confidence": "medium", "uncertainty": "The operational cause is unknown.",
                "evidence": [{"file": "metrics.json", "index": 1}, {"file": "logs.json", "index": 0},
                             {"file": "traces.json", "index": 0}],
            })},
        ]
        responses = [io.BytesIO(json.dumps({
            "model": "qwen3:14b", "message": reply, "done": True, "done_reason": "stop",
        }).encode()) for reply in replies]
        with patch.dict("os.environ", {}, clear=True), \
             patch("urllib.request.urlopen", side_effect=responses) as fetch, \
             contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            status = main([str(self.bundle), "--output", str(self.output)])
        self.assertEqual(status, 0)
        first = json.loads(fetch.call_args_list[0].args[0].data)
        self.assertEqual(first["model"], "qwen3:14b")
        self.assertFalse(first["think"])
        self.assertEqual(first["options"]["num_ctx"], 32768)
        self.assertEqual(first["options"]["num_predict"], 2048)
        second = json.loads(fetch.call_args_list[1].args[0].data)
        self.assertEqual([item["role"] for item in second["messages"][-3:]], ["tool"] * 3)
        metadata = json.loads((self.output / "metadata.json").read_text())
        self.assertEqual(metadata["provider"], "ollama")
        self.assertEqual(metadata["model"], "qwen3:14b")
        self.assertEqual(metadata["status"], "completed")
        self.assertEqual(metadata["page_chars"], 2000)
        self.assertEqual(metadata["max_output_tokens"], 2048)
        self.assertIn("[metrics.json:1]", (self.output / "diagnosis.md").read_text())
        self.assertEqual(json.loads((self.output / "diagnosis.json").read_text())["hypothesis"]["component"], "rate")

    def test_local_output_budget_can_be_overridden_and_invalid_values_rejected(self):
        with patch.dict("os.environ", {}, clear=True), patch("agent.OllamaProvider") as provider, \
             patch("agent.diagnose") as investigation, contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(main([str(self.bundle), "--ollama-context", "16384",
                                   "--ollama-output-tokens", "1024", "--verbose"]), 0)
        provider.assert_called_once_with("http://localhost:11434", 16384, max_output_tokens=1024)
        self.assertEqual(investigation.call_args.kwargs, {"verbose": True})
        for value in ("0", "-1", "32768"):
            with self.subTest(value=value), contextlib.redirect_stderr(io.StringIO()), \
                 self.assertRaises(SystemExit):
                main([str(self.bundle), "--ollama-output-tokens", value, "--dry-run"])


if __name__ == "__main__":
    unittest.main()
