import io
import json
import unittest
import urllib.error
from unittest.mock import patch

from agent import READ_TOOL
from llm import OllamaProvider


class OllamaTests(unittest.TestCase):
    def setUp(self):
        self.provider = OllamaProvider()
        self.history = [{"role": "developer", "content": "Inspect evidence."},
                        {"role": "user", "content": "Investigate errors."}]

    def response(self, message, **overrides):
        return io.BytesIO(json.dumps({
            "model": "qwen3:8b", "created_at": "2026-11-03T00:00:00Z", "message": message,
            "done": True, "done_reason": "stop", "prompt_eval_count": 100, "eval_count": 50,
            **overrides,
        }).encode())

    def test_native_request_and_parallel_tool_results_survive_next_turn(self):
        calls = [{"function": {"name": "read_evidence", "arguments": {
            "file": file, "contains": [], "offset": 0, "limit": 3,
        }}} for file in ("metrics.json", "logs.json")]
        first = self.response({"role": "assistant", "content": "Checking evidence.",
                               "thinking": "private model output", "tool_calls": calls})
        final = self.response({"role": "assistant", "content": "Inconclusive."})
        with patch("urllib.request.urlopen", side_effect=[first, final]) as fetch:
            result = self.provider.generate_response("qwen3:8b", self.history, [READ_TOOL], False)
            self.assertEqual(result["status"], "completed")
            self.assertEqual(result["usage"], {"input_tokens": 100, "output_tokens": 50})
            self.history.extend(result["output"])
            normalized_calls = [item for item in result["output"] if item["type"] == "function_call"]
            self.assertEqual(len({item["call_id"] for item in normalized_calls}), 2)
            for call in normalized_calls:
                self.history.append({"type": "function_call_output", "call_id": call["call_id"],
                                     "output": '{"records": []}'})
            self.provider.generate_response("qwen3:8b", self.history, [READ_TOOL], True)
        request = fetch.call_args_list[0].args[0]
        self.assertEqual(request.full_url, "http://localhost:11434/api/chat")
        payload = json.loads(request.data)
        self.assertFalse(payload["stream"])
        self.assertEqual(payload["messages"][0]["role"], "system")
        self.assertEqual(payload["options"]["num_ctx"], 32768)
        self.assertEqual(payload["options"]["num_predict"], 2048)
        self.assertEqual(payload["tools"][0]["function"]["parameters"], READ_TOOL["parameters"])
        second = json.loads(fetch.call_args_list[1].args[0].data)
        self.assertNotIn("tools", second)
        self.assertEqual(second["messages"][2]["thinking"], "private model output")
        self.assertEqual(len(second["messages"][2]["tool_calls"]), 2)
        self.assertEqual([item["tool_name"] for item in second["messages"][-2:]], ["read_evidence"] * 2)

    def test_context_budget_stops_before_silent_evidence_truncation(self):
        self.history.append({"role": "user", "content": "x" * self.provider.num_ctx})
        with patch("urllib.request.urlopen") as fetch:
            with self.assertRaisesRegex(ValueError, "evidence was not truncated"):
                self.provider.generate_response("qwen3:8b", self.history, [READ_TOOL], False)
        fetch.assert_not_called()

    def test_observed_prefix_tokens_allow_evidence_without_increasing_context(self):
        self.history.append({"role": "user", "content": "p" * 12000})
        replies = [self.response({"role": "assistant", "content": "Next"}, prompt_eval_count=3000),
                   self.response({"role": "assistant", "content": "Done"}, prompt_eval_count=8000)]
        with patch("urllib.request.urlopen", side_effect=replies) as fetch:
            self.provider.generate_response("qwen3:14b", self.history, [READ_TOOL], False)
            self.history.append({"role": "user", "content": "e" * 20000})
            self.provider.generate_response("qwen3:14b", self.history, [READ_TOOL], False)
        self.assertEqual(fetch.call_count, 2)
        # A changed prefix or model must not reuse a previous token count.
        for model, history in (("other-model", self.history),
                               ("qwen3:14b", [{"role": "user", "content": "changed"}, *self.history[1:]])):
            with self.subTest(model=model), patch("urllib.request.urlopen") as fetch:
                with self.assertRaisesRegex(ValueError, "evidence was not truncated"):
                    self.provider.generate_response(model, history, [READ_TOOL], False)
            fetch.assert_not_called()

    def test_token_prefix_optimization_still_blocks_an_oversized_new_observation(self):
        with patch("urllib.request.urlopen", return_value=self.response(
                {"role": "assistant", "content": "Next"}, prompt_eval_count=1000)):
            self.provider.generate_response("qwen3:14b", self.history, [READ_TOOL], False)
        self.history.append({"role": "user", "content": "x" * self.provider.num_ctx})
        with patch("urllib.request.urlopen") as fetch:
            with self.assertRaisesRegex(ValueError, "evidence was not truncated"):
                self.provider.generate_response("qwen3:14b", self.history, [READ_TOOL], False)
        fetch.assert_not_called()

    def test_tools_can_be_reenabled_after_rejected_diagnosis_without_losing_token_bound(self):
        self.history.append({"role": "user", "content": "p" * 12000})
        replies = [self.response({"role": "assistant", "content": "Next"}, prompt_eval_count=3000),
                   self.response({"role": "assistant", "content": "Draft"}, prompt_eval_count=8000),
                   self.response({"role": "assistant", "content": "Corrected"}, prompt_eval_count=8500)]
        with patch("urllib.request.urlopen", side_effect=replies) as fetch:
            self.provider.generate_response("qwen3:14b", self.history, [READ_TOOL], False)
            self.history.append({"role": "user", "content": "e" * 20000})
            self.provider.generate_response("qwen3:14b", self.history, [READ_TOOL], True)
            self.history.append({"role": "user", "content": "Correct the unsupported citation."})
            self.provider.generate_response("qwen3:14b", self.history, [READ_TOOL], False)
        self.assertEqual(fetch.call_count, 3)
        self.assertNotIn("tools", json.loads(fetch.call_args_list[1].args[0].data))
        self.assertIn("tools", json.loads(fetch.call_args_list[2].args[0].data))

    def test_token_limit_does_not_count_as_completed_diagnosis(self):
        with patch("urllib.request.urlopen", return_value=self.response(
                {"role": "assistant", "content": "Partial diagnosis"}, done_reason="length")):
            result = self.provider.generate_response("qwen3:8b", self.history, [READ_TOOL], True)
        self.assertEqual(result["status"], "incomplete")

    def test_server_and_missing_model_errors_are_actionable(self):
        errors = [
            (urllib.error.URLError("connection refused"), "ollama serve"),
            (urllib.error.HTTPError("http://localhost", 404, "missing", {},
                                    io.BytesIO(b'{"error":"model not found; pull it first"}')), "pull it first"),
        ]
        for error, expected in errors:
            with self.subTest(error=error), patch("urllib.request.urlopen", side_effect=error):
                with self.assertRaisesRegex(RuntimeError, expected):
                    self.provider.generate_response("qwen3:8b", self.history, [READ_TOOL], False)

    def test_host_without_scheme_and_malformed_call_can_be_replayed(self):
        self.assertEqual(OllamaProvider("127.0.0.1:11434").base_url, "http://127.0.0.1:11434")
        self.history.extend([
            {"type": "function_call", "name": "read_evidence", "call_id": "bad", "arguments": "not JSON"},
            {"type": "function_call_output", "call_id": "bad", "output": '{"error":"invalid arguments"}'},
        ])
        messages = self.provider.messages(self.history)
        self.assertEqual(messages[-1]["role"], "tool")
        self.assertIn("invalid arguments", messages[-1]["content"])


if __name__ == "__main__":
    unittest.main()
