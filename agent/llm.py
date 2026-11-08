"""One local Ollama client, using its native message and tool format."""

import json
import urllib.error
import urllib.request


class Ollama:
    def __init__(self, model="qwen3:14b", url="http://localhost:11434", context=32768, output_tokens=2048):
        self.model, self.url = model, url.rstrip("/")
        self.context, self.output_tokens = context, output_tokens
        self.usage = []
        self._sent_count, self._prompt_tokens = 0, None

    def chat(self, messages, tools):
        payload = {"model": self.model, "messages": messages, "stream": False, "think": False,
                   "options": {"num_ctx": self.context, "num_predict": self.output_tokens, "temperature": 0}}
        if tools:
            payload["tools"] = [{"type": "function", "function": {
                key: tool[key] for key in ("name", "description", "parameters")}} for tool in tools]
        # This client belongs to one append-only investigation. Bound appended
        # content by bytes; use the server's token count for the existing prefix.
        if self._prompt_tokens is None:
            bound = len(json.dumps(payload, ensure_ascii=False).encode())
        else:
            bound = self._prompt_tokens + len(json.dumps(messages[self._sent_count:], ensure_ascii=False).encode())
        if bound + self.output_tokens + 1024 > self.context:
            raise RuntimeError("Context budget exceeded; increase --context or use smaller evidence pages")
        request = urllib.request.Request(self.url + "/api/chat", data=json.dumps(payload).encode(),
                                         headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=600) as response:
                result = json.load(response)
        except urllib.error.URLError as error:
            raise RuntimeError(f"Cannot query Ollama at {self.url}: {error}") from error
        self.usage.append({"input_tokens": result.get("prompt_eval_count"), "output_tokens": result.get("eval_count")})
        if result.get("error") or not isinstance(result.get("message"), dict):
            raise RuntimeError("Invalid Ollama response: " + str(result.get("error", "missing message")))
        if not result.get("done") or result.get("done_reason") == "length":
            raise RuntimeError("Ollama output was incomplete; no diagnosis published")
        tokens = result.get("prompt_eval_count")
        self._prompt_tokens = tokens if type(tokens) is int and tokens > 0 else None
        self._sent_count = len(messages)
        return result["message"]
