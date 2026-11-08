"""SDK-managed agent execution with local evidence and audit hooks."""

import copy
import json
import sys

from agents import Agent, FunctionTool, ModelSettings, Runner, RunConfig, RunHooks, get_current_trace
from agents.models.openai_provider import OpenAIProvider
from openai.types.shared import Reasoning

from evidence import FILES, READ_TOOL, TRACE_TOOL
from summaries import SUMMARY_TOOL, summarize


class Investigation(RunHooks):
    def __init__(self, evidence, instructions, max_turns, verbose=False):
        self.evidence, self.instructions = evidence, instructions
        self.max_turns, self.verbose = max_turns, verbose
        self.seen = {name: set() for name in FILES}
        self.transcript = []
        self.usage = []
        self.trace_id = None
        self.tracing = False
        self.tool_calls = 0

    def tool(self, definition, handler):
        async def invoke(context, arguments):
            try:
                result = handler(**json.loads(arguments))
                if definition["name"] != "summarize_evidence":
                    self.seen[result["file"]].update(record["index"] for record in result["records"])
            except (ValueError, TypeError, KeyError) as error:
                result = {"error": str(error)}
            output = json.dumps(result, ensure_ascii=False)
            self.tool_calls += 1
            self.transcript.append({"type": "function_call_output", "call_id": context.tool_call_id, "output": output})
            if self.verbose:
                print(definition["name"], arguments, output, file=sys.stderr, flush=True)
            return output
        return FunctionTool(name=definition["name"], description=definition["description"],
                            params_json_schema=definition["parameters"], on_invoke_tool=invoke)

    async def on_llm_start(self, context, agent, system_prompt, input_items):
        self.transcript = [{"role": "system", "content": system_prompt}, *copy.deepcopy(input_items)]
        current = get_current_trace()
        if current is not None and self.tracing:
            self.trace_id = current.trace_id
        print(f"Investigation {len(self.usage) + 1}/{self.max_turns}", file=sys.stderr, flush=True)

    async def on_llm_end(self, context, agent, response):
        self.transcript.extend(item.model_dump(mode="json", exclude_none=True) for item in response.output)
        usage = response.usage
        self.usage.append({"response_id": response.response_id, "request_id": response.request_id,
                           "input_tokens": usage.input_tokens, "output_tokens": usage.output_tokens,
                           "cached_input_tokens": usage.input_tokens_details.cached_tokens,
                           "total_tokens": usage.total_tokens,
                           "reasoning_tokens": usage.output_tokens_details.reasoning_tokens})
        if any(getattr(item, "status", None) in ("incomplete", "in_progress") for item in response.output):
            raise RuntimeError("Model output was incomplete; no diagnosis published")

    async def run(self, model, max_output_tokens, reasoning_effort, tracing):
        self.tracing = tracing
        settings = ModelSettings(max_tokens=max_output_tokens, truncation="disabled", store=False,
                                 response_include=["reasoning.encrypted_content"],
                                 reasoning=Reasoning(effort=reasoning_effort) if reasoning_effort != "auto" else None)
        agent = Agent(name="Telemetry investigator", instructions=self.instructions, model=model,
                      model_settings=settings, tools=[
                          self.tool(READ_TOOL, self.evidence.read),
                          self.tool(TRACE_TOOL, self.evidence.read_trace),
                          self.tool(SUMMARY_TOOL, lambda **args: summarize(self.evidence.rows, **args)),
                      ])
        prompt = self.evidence.prompt + "\nInventory:\n" + json.dumps(self.evidence.inventory)
        result = await Runner.run(agent, prompt, hooks=self, max_turns=self.max_turns,
                                  run_config=RunConfig(model_provider=OpenAIProvider(use_responses=True),
                                                       workflow_name="Hotel reservation RCA",
                                                       tracing_disabled=not tracing))
        self.transcript = [{"role": "system", "content": self.instructions}, *result.to_input_list()]
        if result.interruptions:
            raise RuntimeError("Investigation paused without a final diagnosis")
        return result.final_output
