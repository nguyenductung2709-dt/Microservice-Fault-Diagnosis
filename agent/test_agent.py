import gzip
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from agent import diagnose, load_environment, validate_citations
from agents import Model, ModelResponse, MaxTurnsExceeded, ModelBehaviorError
from agents.usage import Usage
from openai import AsyncOpenAI, omit
from agents.models.openai_responses import OpenAIResponsesModel
from openai.types.responses import Response, ResponseReasoningItem, ResponseFunctionToolCall, ResponseOutputMessage, ResponseOutputText
import itertools
from evidence import Evidence, FILES


class FakeModel(Model):
    def __init__(self, replies):
        self.replies = iter(replies)
        self.requests = []

    async def get_response(self, **kwargs):
        self.requests.append(kwargs)
        response = next(self.replies)
        if isinstance(response, Exception):
            raise response
        return ModelResponse(output=response, usage=Usage(requests=1, input_tokens=100,
                                                          output_tokens=20, total_tokens=120),
                             response_id=f"response-{len(self.requests)}")

    def stream_response(self, **kwargs):
        raise NotImplementedError


CALL_IDS = itertools.count()


def call(name="read_evidence", **arguments):
    index = next(CALL_IDS)
    return [ResponseFunctionToolCall(type="function_call", id=f"fc-{index}", call_id=f"call-{index}",
                                     name=name, arguments=json.dumps(arguments))]


def message(text, status="completed"):
    return [ResponseOutputMessage(type="message", id="answer", role="assistant", status=status,
                                  content=[ResponseOutputText(type="output_text", text=text, annotations=[])])]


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

    def test_local_env_is_loaded_without_overriding_shell_values(self):
        path = self.root / ".env"
        path.write_text('OPENAI_API_KEY="test-only-key"\nOPENAI_DEFAULT_MODEL=gpt-5.4-mini\n')
        with patch.dict(os.environ, {}, clear=True):
            load_environment(path)
            self.assertEqual(os.environ["OPENAI_API_KEY"], "test-only-key")
            self.assertEqual(os.environ["OPENAI_DEFAULT_MODEL"], "gpt-5.4-mini")
        with patch.dict(os.environ, {"OPENAI_API_KEY": "existing-test-key"}, clear=True):
            load_environment(path)
            self.assertEqual(os.environ["OPENAI_API_KEY"], "existing-test-key")

    def test_default_env_location_is_independent_of_working_directory(self):
        path = self.root / ".env"
        path.write_text("OPENAI_API_KEY=test-only-key\n")
        with patch("agent.ENV_FILE", path), patch.dict(os.environ, {}, clear=True):
            load_environment()
            self.assertEqual(os.environ["OPENAI_API_KEY"], "test-only-key")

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
        client = FakeModel([call(file="logs.json", contains=["service:profile"], offset=0, limit=3),
                             message("Observed slow profile lookup [logs.json:0]. Cause unresolved.")])
        report = diagnose(Evidence(self.bundle), self.output, model=client, tracing=False)
        self.assertTrue(report.exists())
        metadata = json.loads((self.output / "metadata.json").read_text())
        self.assertEqual(metadata["status"], "completed")
        self.assertIsNone(metadata["trace_id"])
        self.assertEqual(metadata["inspected_records"]["logs.json"], [0])
        self.assertEqual(client.requests[1]["input"][-1]["type"], "function_call_output")
        self.assertEqual(metadata["tool_calls"], 1)
        self.assertEqual(metadata["usage"][0]["input_tokens"], 100)

    def test_aggregate_pointers_are_not_inspected_citations(self):
        client = FakeModel([call("summarize_evidence", file="logs.json", service="profile",
                                 operation="profile.lookup.completed", start_utc="1970-01-01T00:00:00Z",
                                 end_utc="1970-01-01T00:00:10Z", buckets=2),
                             message("Slow [logs.json:0]")])
        with self.assertRaisesRegex(ValueError, "Uninspected"):
            diagnose(Evidence(self.bundle), self.output, model=client, tracing=False)
        self.assertFalse((self.output / "diagnosis.md").exists())
        self.assertTrue((self.output / "transcript.json").exists())

    def test_no_automatic_queries_are_added_after_empty_model_reply(self):
        client = FakeModel([message("")])
        with self.assertRaisesRegex(RuntimeError, "no diagnosis"):
            diagnose(Evidence(self.bundle), self.output, model=client, tracing=False)
        self.assertEqual(len(client.requests), 1)
        transcript = json.loads((self.output / "transcript.json").read_text())
        self.assertFalse(any(item.get("type") == "function_call_output" for item in transcript))

    def test_sdk_turn_limit_preserves_partial_investigation(self):
        client = FakeModel([call(file="logs.json", contains=[], offset=0, limit=3),
                            call(file="metrics.json", contains=[], offset=0, limit=3)])
        with self.assertRaises(MaxTurnsExceeded):
            diagnose(Evidence(self.bundle), self.output, model=client, max_turns=2, tracing=False)
        metadata = json.loads((self.output / "metadata.json").read_text())
        self.assertEqual(metadata["status"], "failed")
        self.assertEqual(metadata["tool_calls"], 2)
        self.assertFalse((self.output / "diagnosis.md").exists())
        transcript = json.loads((self.output / "transcript.json").read_text())
        self.assertEqual(sum(item.get("type") == "function_call_output" for item in transcript), 2)

    def test_responses_transport_preserves_reasoning_and_tool_results(self):
        reasoning = ResponseReasoningItem(type="reasoning", id="reasoning-1", summary=[],
                                         encrypted_content="encrypted-reasoning-state")
        first = [reasoning, *call(file="logs.json", contains=[], offset=0, limit=3)]
        usage = {"input_tokens": 100, "output_tokens": 20, "total_tokens": 120,
                 "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0},
                 "output_tokens_details": {"reasoning_tokens": 10}}
        responses = [Response(id=f"response-{index}", object="response", created_at=0,
                              model="gpt-5.4-mini", status="completed", output=items,
                              tools=[], parallel_tool_calls=True, tool_choice="auto", usage=usage)
                     for index, items in enumerate((first, message("Observed latency [logs.json:0]")))]
        client = AsyncOpenAI(api_key="test-key")
        create = AsyncMock(side_effect=responses)
        model = OpenAIResponsesModel(model="gpt-5.4-mini", openai_client=client)
        with patch.object(client.responses, "create", create):
            report = diagnose(Evidence(self.bundle), self.output, model=model, tracing=False)
        self.assertTrue(report.exists())
        request = create.call_args_list[0].kwargs
        self.assertEqual(request["model"], "gpt-5.4-mini")
        self.assertFalse(request["store"])
        self.assertEqual(request["max_output_tokens"], 8192)
        self.assertEqual(request["truncation"], "disabled")
        self.assertEqual(request["reasoning"].effort, "low")
        self.assertIs(request["temperature"], omit)
        self.assertIn("reasoning.encrypted_content", request["include"])
        followup = create.call_args_list[1].kwargs["input"]
        self.assertTrue(any(item.get("encrypted_content") == "encrypted-reasoning-state" for item in followup))
        self.assertTrue(any(item.get("type") == "function_call_output"
                            and item["call_id"] == first[1].call_id for item in followup))
        metadata = json.loads((self.output / "metadata.json").read_text())
        self.assertEqual(metadata["usage"][0]["reasoning_tokens"], 10)

    def test_unknown_tools_are_rejected_by_sdk(self):
        client = FakeModel([call("shell", command="read secret")])
        with self.assertRaises(ModelBehaviorError):
            diagnose(Evidence(self.bundle), self.output, model=client, tracing=False)
        self.assertFalse((self.output / "diagnosis.md").exists())

    def test_incomplete_model_output_is_not_published(self):
        client = FakeModel([message("Partial answer [logs.json:0]", status="incomplete")])
        with self.assertRaisesRegex(RuntimeError, "incomplete"):
            diagnose(Evidence(self.bundle), self.output, model=client, tracing=False)
        self.assertFalse((self.output / "diagnosis.md").exists())
        transcript = json.loads((self.output / "transcript.json").read_text())
        self.assertEqual(transcript[-1]["status"], "incomplete")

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
