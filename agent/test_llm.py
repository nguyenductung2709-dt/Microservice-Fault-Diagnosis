import io
import json
import unittest
from unittest.mock import patch

from llm import Ollama


class OllamaTests(unittest.TestCase):
    def test_native_tools_and_usage_are_preserved(self):
        response = {"done": True, "message": {"role": "assistant", "content": "", "tool_calls": [
            {"function": {"name": "read_evidence", "arguments": {"file": "logs.json"}}}]},
                    "prompt_eval_count": 200, "eval_count": 20}
        with patch("urllib.request.urlopen", return_value=io.BytesIO(json.dumps(response).encode())) as request:
            client = Ollama()
            reply = client.chat([{"role": "user", "content": "Investigate"}], [
                {"name": "read_evidence", "description": "Read", "parameters": {"type": "object"}}])
        payload = json.loads(request.call_args.args[0].data)
        self.assertFalse(payload["think"])
        self.assertEqual(payload["tools"][0]["function"]["name"], "read_evidence")
        self.assertEqual(reply["tool_calls"], response["message"]["tool_calls"])
        self.assertEqual(client.usage[0]["input_tokens"], 200)

    def test_context_overflow_is_rejected_before_sending(self):
        with patch("urllib.request.urlopen") as request, self.assertRaisesRegex(RuntimeError, "Context budget"):
            Ollama(context=4096).chat([{"role": "user", "content": "x" * 5000}], [])
        request.assert_not_called()

    def test_truncated_or_failed_responses_cannot_publish_a_diagnosis(self):
        for response in ({"done": True, "done_reason": "length", "message": {"content": "partial"}},
                         {"error": "model unavailable"}):
            with self.subTest(response=response), patch("urllib.request.urlopen", return_value=io.BytesIO(json.dumps(response).encode())), self.assertRaises(RuntimeError):
                Ollama().chat([{"role": "user", "content": "Investigate"}], [])
