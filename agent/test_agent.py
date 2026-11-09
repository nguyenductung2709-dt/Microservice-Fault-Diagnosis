import gzip
import itertools
import json
import os
import re
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from agent import diagnose, load_environment, validate_citations
from incident import Incident
from monitoring import Monitoring, QueryResult
from agents import Model, ModelResponse, MaxTurnsExceeded, ModelBehaviorError
from agents.usage import Usage
from openai import AsyncOpenAI, omit
from agents.models.openai_responses import OpenAIResponsesModel
from openai.types.responses import Response, ResponseReasoningItem, ResponseFunctionToolCall, ResponseOutputMessage, ResponseOutputText


class FakeModel(Model):
    def __init__(self, replies):
        self.replies = iter(replies)
        self.requests = []
        self.choices = []

    async def get_response(self, **kwargs):
        self.requests.append(kwargs)
        self.choices.append(kwargs["model_settings"].tool_choice)
        response = next(self.replies)
        if isinstance(response, Exception):
            raise response
        return ModelResponse(output=response, usage=Usage(requests=1, input_tokens=100,
                                                          output_tokens=20, total_tokens=120),
                             response_id=f"response-{len(self.requests)}")

    def stream_response(self, **kwargs):
        raise NotImplementedError


CALL_IDS = itertools.count()


def call(name="query_metrics", **arguments):
    index = next(CALL_IDS)
    if name == "query_metrics" and not arguments:
        arguments = dict(query="up", start_utc="1970-01-01T00:00:00Z",
                         end_utc="1970-01-01T00:01:00Z", step_seconds=10, limit=3)
    return [ResponseFunctionToolCall(type="function_call", id=f"fc-{index}", call_id=f"call-{index}",
                                     name=name, arguments=json.dumps(arguments))]


def message(text, status="completed", **overrides):
    if text and status == 'completed':
        references = re.findall(r'query:\d+', text)
        text = json.dumps({**dict(classification='inconclusive', summary=text, mechanism='', confidence='low',
                              affected_requests=[], claims=[dict(kind='limitation', text=text, query_ids=references)],
                              alternatives=[], limitations=[]), **overrides})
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
        self.context = dict(symptom="Hotel searches appear slow", start_utc="1970-01-01T00:00:00Z",
                            end_utc="1970-01-01T00:01:00Z")
        (self.bundle / "incident.json").write_text(json.dumps(self.context))
        self.monitoring = Monitoring(Incident.load(self.root))
        self.result = QueryResult({"series": [], "partial": False}, [{"backend": "prometheus", "response": {"full": "native data"}}])
        mock = patch.object(self.monitoring, "query_metrics", return_value=self.result)
        self.query = mock.start()
        self.addCleanup(mock.stop)

    def test_context_load_does_not_read_telemetry_or_control(self):
        (self.bundle / "metrics.json.gz").write_bytes(b"not valid gzip")
        (self.root / "control").mkdir()
        (self.root / "control/ground_truth.json").write_text("private cause")
        loaded = Incident.load(self.root)
        self.assertEqual(loaded, Incident(**self.context))
        self.assertNotIn("private cause", loaded.prompt)
        self.assertNotIn(str(self.root), loaded.prompt)
        (self.bundle / "incident.json").unlink()
        (self.bundle / "incident.json").symlink_to(self.root / "control/ground_truth.json")
        with self.assertRaises(ValueError):
            Incident.load(self.root)

    def test_invalid_observation_windows(self):
        for start, end in ((self.context["end_utc"], self.context["start_utc"]),
                           ("1970-01-01T00:00:00", self.context["end_utc"]),
                           (self.context["start_utc"], "1970-01-03T00:00:00Z")):
            with self.subTest(start=start, end=end), self.assertRaises(ValueError):
                Incident("Slow", start, end)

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

    def test_native_tool_loop_saves_full_query_receipt_and_cited_report(self):
        client = FakeModel([call(), message("Insufficient data to identify a cause [query:1].")])
        report = diagnose(self.monitoring, self.output, model=client, tracing=False)
        self.assertTrue(report.exists())
        metadata = json.loads((self.output / "metadata.json").read_text())
        self.assertEqual(metadata["status"], "completed")
        self.assertIsNone(metadata["trace_id"])
        receipt_path = self.output / metadata["queries"]["query:1"]["file"]
        with gzip.open(receipt_path, "rt") as handle:
            receipt = json.load(handle)
        self.assertEqual(receipt["source_requests"], self.result.sources)
        self.assertEqual(receipt["response"]["query_id"], "query:1")
        self.assertEqual(receipt["arguments"]["query"], "up")
        self.assertEqual(client.requests[1]["input"][-1]["type"], "function_call_output")
        self.assertEqual(metadata["tool_calls"], 1)
        self.assertEqual(metadata["usage"][0]["input_tokens"], 100)
        self.assertEqual(client.requests[0]["input"], [{"role": "user", "content": self.monitoring.incident.prompt}])
        self.assertEqual({tool.name for tool in client.requests[0]["tools"]},
                         {"query_metrics", "query_logs", "find_traces", "get_trace", "discover_schema",
                          "aggregate_logs", "aggregate_metrics", "record_hypothesis", "compare_dependency"})

    def test_parallel_tools_have_unique_query_ids(self):
        client = FakeModel([[*call(), *call()], message("Unresolved [query:1, query:2].")])
        diagnose(self.monitoring, self.output, model=client, tracing=False)
        metadata = json.loads((self.output / "metadata.json").read_text())
        self.assertEqual(set(metadata["queries"]), {"query:1", "query:2"})
        self.assertEqual(len(list((self.output / "queries").iterdir())), 2)
        self.assertEqual(self.query.call_count, 1)
        self.assertEqual(metadata['reused_queries'], 1)
        with gzip.open(self.output / 'queries/query-0002.json.gz', 'rt') as handle:
            self.assertEqual(json.load(handle)['reused_query_id'], 'query:1')

    def test_tool_errors_are_recorded_and_can_be_cited_as_limitations(self):
        self.query.side_effect = ValueError("Invalid query window")
        client = FakeModel([call(), message("Unable to query evidence [query:1].")])
        diagnose(self.monitoring, self.output, model=client, tracing=False)
        with gzip.open(self.output / "queries/query-0001.json.gz", "rt") as handle:
            receipt = json.load(handle)
        self.assertEqual(receipt["response"]["status"], "error")
        self.assertIn("Invalid query window", receipt["response"]["error"])

    def test_unknown_citation_prevents_publication_and_retains_audit(self):
        client = FakeModel([call(), message("A cause [query:2]")])
        with self.assertRaisesRegex(ValueError, "Unknown"):
            diagnose(self.monitoring, self.output, model=client, tracing=False)
        self.assertFalse((self.output / "diagnosis.md").exists())
        self.assertTrue((self.output / "transcript.json").exists())

    def test_no_automatic_queries_are_added_after_empty_model_reply(self):
        client = FakeModel([message("")])
        with self.assertRaises((RuntimeError, ModelBehaviorError)):
            diagnose(self.monitoring, self.output, model=client, tracing=False)
        self.assertEqual(len(client.requests), 1)
        self.query.assert_not_called()
        self.assertEqual(list((self.output / "queries").iterdir()), [])

    def test_last_turn_disables_tools_and_publishes_uncertainty(self):
        client = FakeModel([call(), message('Insufficient evidence [query:1]')])
        diagnose(self.monitoring, self.output, model=client, max_turns=2, tracing=False)
        self.assertEqual(client.requests[-1]['model_settings'].tool_choice, 'none')
        self.assertIn('FINAL REPORT ONLY', client.requests[-1]['system_instructions'])
        metadata = json.loads((self.output / 'metadata.json').read_text())
        self.assertEqual(metadata['status'], 'completed')
        self.assertEqual(metadata['backend_queries'], 1)
        self.assertEqual(json.loads((self.output / 'diagnosis.json').read_text())['classification'], 'inconclusive')

    def test_model_ignoring_final_turn_cannot_execute_more_queries(self):
        client = FakeModel([call(), call(query='other', start_utc=self.context['start_utc'],
                                      end_utc=self.context['end_utc'], step_seconds=10, limit=3)])
        with self.assertRaises(MaxTurnsExceeded):
            diagnose(self.monitoring, self.output, model=client, max_turns=2, tracing=False)
        self.assertEqual(self.query.call_count, 1)
        self.assertFalse((self.output / 'diagnosis.md').exists())

    def test_responses_transport_preserves_reasoning_and_tool_results(self):
        reasoning = ResponseReasoningItem(type="reasoning", id="reasoning-1", summary=[],
                                         encrypted_content="encrypted-reasoning-state")
        first = [reasoning, *call()]
        usage = {"input_tokens": 100, "output_tokens": 20, "total_tokens": 120,
                 "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0},
                 "output_tokens_details": {"reasoning_tokens": 10}}
        responses = [Response(id=f"response-{index}", object="response", created_at=0,
                              model="gpt-5.4-mini", status="completed", output=items,
                              tools=[], parallel_tool_calls=True, tool_choice="auto", usage=usage)
                     for index, items in enumerate((first, message("Unresolved [query:1]")))]
        client = AsyncOpenAI(api_key="test-key")
        create = AsyncMock(side_effect=responses)
        model = OpenAIResponsesModel(model="gpt-5.4-mini", openai_client=client)
        with patch.object(client.responses, "create", create):
            report = diagnose(self.monitoring, self.output, model=model, tracing=False)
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
            diagnose(self.monitoring, self.output, model=client, tracing=False)
        self.assertFalse((self.output / "diagnosis.md").exists())

    def test_incomplete_model_output_is_not_published(self):
        client = FakeModel([message("Partial answer [query:1]", status="incomplete")])
        with self.assertRaisesRegex(RuntimeError, "incomplete"):
            diagnose(self.monitoring, self.output, model=client, tracing=False)
        self.assertFalse((self.output / "diagnosis.md").exists())
        transcript = json.loads((self.output / "transcript.json").read_text())
        self.assertEqual(transcript[-1]["status"], "incomplete")

    def test_citations_require_actual_query_ids(self):
        queries = {"query:1": {}, "query:2": {}}
        for text in ("Evidence [query:1]", "[query:1, query:2]", "[query:1; query:2]"):
            validate_citations(text, queries)
        for text in ("No citations", "[query:1-2]", "[query:3]", "[query:1, query:3]",
                     "[logs.json:0] [query:1]", "[query:01]"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                validate_citations(text, queries)

    def test_failed_queries_can_be_retried(self):
        self.query.side_effect = [ValueError('temporary timeout'), self.result]
        client = FakeModel([call(), call(), message('Limited evidence [query:2]')])
        diagnose(self.monitoring, self.output, model=client, tracing=False)
        self.assertEqual(self.query.call_count, 2)

    def test_hypothesis_ledger_rejects_unknown_evidence_and_saves_valid_updates(self):
        args = dict(hypothesis_id='', explanation='Dependency requests became more frequent', status='testing',
                    supporting_queries=['query:1'], contradicting_queries=[], next_measurement='Measure work per request')
        client = FakeModel([call(), call('record_hypothesis', **args), message('Unresolved [query:1]')])
        diagnose(self.monitoring, self.output, model=client, tracing=False)
        ledger = json.loads((self.output / 'hypotheses.json').read_text())
        self.assertEqual(ledger['H1']['supporting_queries'], ['query:1'])
        self.assertEqual(ledger['H1']['next_measurement'], 'Measure work per request')
        self.assertEqual(self.query.call_count, 1)


    def test_runtime_requests_a_hypothesis_checkpoint_before_budget_is_spent(self):
        args = dict(hypothesis_id='', explanation='Compare dependency latency with work per request', status='testing',
                    supporting_queries=['query:1'], contradicting_queries=[], next_measurement='Measure dependency work per request')
        client = FakeModel([call(), call(), call(), call(), call('record_hypothesis', **args),
                            message('Cause unresolved [query:1]')])
        diagnose(self.monitoring, self.output, model=client, tracing=False)
        self.assertEqual(client.choices[4], 'record_hypothesis')
        self.assertEqual(client.choices[5], 'auto')
        self.assertEqual(len(json.loads((self.output / 'hypotheses.json').read_text())), 1)
