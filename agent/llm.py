"""Small provider adapters for the agent's shared investigation loop."""

import json
from copy import deepcopy
import urllib.error
import urllib.request

from reports import REPORT_SCHEMA


OLLAMA_CONTEXT = 32768
OLLAMA_OUTPUT_TOKENS = 2048


class OpenAIProvider:
    settings = {"provider": "openai"}

    def __init__(self, client):
        self.client = client

    def generate_response(self, model, history, tools, final_turn):
        return self.client.responses.create(
            model=model, input=history, tools=tools,
            tool_choice="none" if final_turn else "auto",
            max_output_tokens=6000, store=False,
            include=["reasoning.encrypted_content"],
        ).model_dump(exclude_none=True)


class OllamaProvider:
    """Call native /api/chat using stdlib; normalize replies for the shared loop.

    Conversation history uses Responses-style items internally. Only this adapter
    translates them to Ollama messages; no OpenAI SDK or server is involved.
    """

    def __init__(self, base_url="http://localhost:11434", num_ctx=OLLAMA_CONTEXT, timeout=600,
                 max_output_tokens=OLLAMA_OUTPUT_TOKENS):
        self.base_url = (base_url if "://" in base_url else "http://" + base_url).rstrip("/")
        self.num_ctx = num_ctx
        self.timeout = timeout
        self.max_output_tokens = max_output_tokens
        self._last_prompt = None
        self.settings = {"provider": "ollama", "base_url": self.base_url,
                         "num_ctx": num_ctx, "max_output_tokens": max_output_tokens, "think": False,
                         "report_format": "structured"}

    @staticmethod
    def messages(history):
        messages, names = [], {}
        for item in history:
            kind = item.get("type")
            if kind == "function_call":
                names[item["call_id"]] = item["name"]
                try:
                    arguments = json.loads(item["arguments"])
                except (ValueError, TypeError):
                    # The loop already returned a validation error for this call.
                    arguments = {}
                call = {"function": {"name": item["name"], "arguments": arguments}}
                if not messages or messages[-1]["role"] != "assistant":
                    messages.append({"role": "assistant", "content": ""})
                messages[-1].setdefault("tool_calls", []).append(call)
            elif kind == "function_call_output":
                messages.append({"role": "tool", "tool_name": names[item["call_id"]],
                                 "content": item["output"]})
            elif kind == "message":
                message = {"role": "assistant", "content": "\n\n".join(
                    block["text"] for block in item["content"] if block["type"] == "output_text"
                )}
                if item.get("ollama_thinking"):
                    message["thinking"] = item["ollama_thinking"]
                messages.append(message)
            elif item.get("role") in ("developer", "system", "user"):
                messages.append({"role": "system" if item["role"] == "developer" else item["role"],
                                 "content": item["content"]})
            else:
                raise ValueError("Unsupported history item for Ollama")
        return messages

    def generate_response(self, model, history, tools, final_turn):
        payload = {
            "model": model, "messages": self.messages(history), "stream": False,
            "think": False,
            "options": {"num_ctx": self.num_ctx, "num_predict": self.max_output_tokens, "temperature": 0},
        }
        if not final_turn:
            payload["tools"] = [
                {"type": "function", "function": {key: tool[key] for key in ("name", "description", "parameters")}}
                for tool in tools
            ]
        else:
            payload["format"] = REPORT_SCHEMA
        # Reuse the server's observed token count only for an identical message
        # prefix. Bound new content and any reintroduced tool definitions by bytes,
        # with extra headroom for chat-template headers and boundary changes.
        # Changed conversations/models fall back to a whole-prompt bound.
        prompt_bound = len(json.dumps(payload, ensure_ascii=False).encode("utf-8")) + 1024
        previous = self._last_prompt
        if (previous and previous["model"] == model
                and payload["messages"][:len(previous["messages"])] == previous["messages"]):
            added = payload["messages"][len(previous["messages"]):]
            prompt_bound = previous["tokens"] + len(json.dumps(added, ensure_ascii=False).encode("utf-8")) + 1024
            if payload.get("tools") and payload["tools"] != previous["tools"]:
                prompt_bound += len(json.dumps(payload["tools"], ensure_ascii=False).encode("utf-8"))
            if payload.get("format") != previous.get("format"):
                prompt_bound += len(json.dumps(payload.get("format")).encode("utf-8"))
        if prompt_bound + payload["options"]["num_predict"] > self.num_ctx:
            raise ValueError(
                "Ollama history exceeds the conservative context budget. Increase "
                "--ollama-context or reduce --page-chars and rerun; evidence was not truncated."
            )
        request = urllib.request.Request(
            self.base_url + "/api/chat", data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                result = json.load(response)
        except urllib.error.HTTPError as error:
            details = error.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"Ollama HTTP {error.code}: {details}") from error
        except urllib.error.URLError as error:
            raise RuntimeError(
                f"Cannot reach Ollama at {self.base_url}: {error.reason}. Start it with 'ollama serve'."
            ) from error
        if result.get("error"):
            raise RuntimeError("Ollama: " + str(result["error"]))
        message = result.get("message")
        if not isinstance(message, dict):
            raise RuntimeError("Ollama returned no assistant message")
        tokens = result.get("prompt_eval_count")
        if type(tokens) is int and tokens > 0:
            self._last_prompt = deepcopy({"model": model, "messages": payload["messages"],
                                          "tools": payload.get("tools"), "format": payload.get("format"), "tokens": tokens})
        else:
            self._last_prompt = None
        output = []
        if message.get("content") or message.get("thinking"):
            output.append({"type": "message", "role": "assistant",
                           "content": [{"type": "output_text", "text": message.get("content", "")}],
                           "ollama_thinking": message.get("thinking", "")})
        for index, call in enumerate(message.get("tool_calls") or []):
            function = call["function"]
            arguments = function.get("arguments", {})
            output.append({"type": "function_call", "name": function["name"],
                           "call_id": f"ollama-{len(history)}-{index}",
                           "arguments": json.dumps(arguments) if isinstance(arguments, dict) else arguments})
        return {
            "id": result.get("created_at"), "model": result.get("model", model),
            "provider_message": message,
            "status": "completed" if result.get("done") and result.get("done_reason") != "length" else "incomplete",
            "usage": {"input_tokens": result.get("prompt_eval_count", 0),
                      "output_tokens": result.get("eval_count", 0)},
            "output": output,
        }
