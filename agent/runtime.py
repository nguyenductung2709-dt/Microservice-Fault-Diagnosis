"""SDK-managed agent execution with live monitoring tools and local audit hooks."""

import asyncio
import copy
import datetime
import gzip
import json
import os
import sys

from agents import Agent, FunctionTool, ModelSettings, Runner, RunConfig, RunHooks, get_current_trace
from agents.run import ModelInputData
from agents.models.openai_provider import OpenAIProvider
from openai.types.shared import Reasoning

from monitoring import TOOLS, BackendError
from report import Diagnosis
from evidence import describe_evidence
from pydantic import ValidationError


# Optional comparison of other model families (added 2026-11-17, after the agent was
# frozen). Only the transport changes: same instructions, tools, budget and checks.
# "rightnow:<model>" uses RightNow AI's Chat Completions API with RIGHTNOW_API_KEY;
# any other model name keeps the original OpenAI Responses path unchanged.
EXTERNAL_PROVIDERS = {'rightnow': ('https://api.rightnowai.co/v1', 'RIGHTNOW_API_KEY')}


def model_provider(model):
    """Return (provider, model name for that provider, whether it is an external provider)."""
    prefix, separator, name = model.partition(':') if isinstance(model, str) else ('', '', model)
    if not separator or prefix not in EXTERNAL_PROVIDERS:
        return OpenAIProvider(use_responses=True), model, False
    base_url, key_name = EXTERNAL_PROVIDERS[prefix]
    key = os.environ.get(key_name)
    if not key:
        raise RuntimeError(f'Set {key_name} in the repository .env to use {prefix} models')
    return OpenAIProvider(api_key=key, base_url=base_url, use_responses=False), name, True


class UnverifiedClaims(Exception):
    pass


class Investigation(RunHooks):
    def __init__(self, monitoring, instructions, max_turns, output, verbose=False, structured_queries=True):
        self.monitoring, self.instructions = monitoring, instructions
        self.output = output
        (output / "queries").mkdir()
        self.max_turns, self.verbose = max_turns, verbose
        self.queries = {}
        self.transcript = []
        self.usage = []
        self.trace_id = None
        self.tracing = False
        self.tool_calls = 0
        self.backend_queries = 0
        self.reused_queries = 0
        self.cache = {}
        self.structured_queries = structured_queries
        self.finalizing = False
        self.results = {}
        self.checkpoints = []
        self.measurement_retries = 0

    async def execute(self, name, parameters):
        try:
            if self.finalizing:
                raise ValueError('Investigation budget is exhausted; return the diagnosis from existing evidence')
            self.backend_queries += 1
            result = await asyncio.to_thread(getattr(self.monitoring, name), **parameters)
            return result.data, result.sources, 'ok'
        except (ValueError, TypeError, KeyError) as error:
            return {'error': str(error)}, [error.source] if isinstance(error, BackendError) else [], 'error'

    def tool(self, definition):
        async def invoke(context, arguments):
            self.tool_calls += 1
            number = self.tool_calls
            query_id = f"query:{number}"
            parameters, sources, reused, cached_evidence = None, [], None, None
            try:
                parameters = json.loads(arguments)
                if not isinstance(parameters, dict):
                    raise ValueError('Tool arguments must be a JSON object')
                if self.finalizing:
                    raise ValueError('Final report turn: use existing evidence')
                key = definition['name'] + ':' + json.dumps(parameters, sort_keys=True)
                if key in self.cache:
                    reused, task = self.cache[key]
                    data, _, status = await task
                    cached_evidence = describe_evidence(definition['name'], parameters, data)
                    self.reused_queries += 1
                    data = {'reused_query_id': reused, 'note': 'Identical query already executed. Use the original result; no new backend request.'}
                else:
                    task = asyncio.create_task(self.execute(definition['name'], parameters))
                    self.cache[key] = (query_id, task)
                    data, sources, status = await task
                    if status == 'error':
                        self.cache.pop(key, None)  # Transient failures may be retried.
            except (ValueError, TypeError, KeyError) as error:
                data, status = {'error': str(error)}, 'error'
            visible = {**data, 'query_id': query_id, 'status': status}
            visible['evidence'] = cached_evidence if reused else describe_evidence(definition['name'], parameters or {}, data)
            filename = f'queries/query-{number:04d}.json.gz'
            receipt = {'query_id': query_id, 'tool': definition['name'], 'arguments': parameters,
                       'received_at': datetime.datetime.now(datetime.timezone.utc).isoformat(),
                       'response': visible, 'source_requests': sources, 'reused_query_id': reused}
            with gzip.open(self.output / filename, 'wt', encoding='utf-8') as handle:
                json.dump(receipt, handle, ensure_ascii=False, allow_nan=False)
            self.results[query_id] = {'tool': definition['name'], **visible}
            self.queries[query_id] = {'tool': definition['name'], 'arguments': parameters,
                                      'status': status, 'file': filename, 'reused_query_id': reused}
            output = json.dumps(visible, ensure_ascii=False)
            self.transcript.append({'type': 'function_call_output', 'call_id': context.tool_call_id, 'output': output})
            if self.verbose:
                print(query_id, definition['name'], arguments, output, file=sys.stderr, flush=True)
            return output
        return FunctionTool(name=definition['name'], description=definition['description'],
                            params_json_schema=copy.deepcopy(definition['parameters']), on_invoke_tool=invoke)

    def prepare_input(self, call):
        turn = len(self.usage) + 1
        # Report one turn early while a numerical repair is still available.
        reserve = 1 if self.measurement_retries < 1 and self.max_turns > 2 else 0
        self.finalizing = turn >= self.max_turns - reserve
        call.agent.model_settings.tool_choice = 'none' if self.finalizing else 'auto'
        budget = f'\nModel turn {turn}/{self.max_turns}. '
        budget += ('FINAL REPORT: tools are disabled. Use existing evidence and state uncertainty.' if self.finalizing else
                   'Use remaining calls for measurements that distinguish explanations. Batch independent calls; finalize when sufficient.')
        return ModelInputData(input=call.model_data.input, instructions=(call.model_data.instructions or '') + budget)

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
        messages = [item for item in response.output if getattr(item, 'type', None) == 'message']
        if messages and not any(getattr(item, 'type', None) == 'function_call' for item in response.output):
            if not any(getattr(part, 'text', '').strip() for item in messages for part in item.content):
                raise RuntimeError('Model returned no diagnosis')
        if any(getattr(item, "status", None) in ("incomplete", "in_progress") for item in response.output):
            raise RuntimeError("Model output was incomplete; no diagnosis published")
        if messages and not any(getattr(item, 'type', None) == 'function_call' for item in response.output):
            text = ''.join(getattr(part, 'text', '') for item in messages for part in item.content)
            try:
                draft = Diagnosis.model_validate_json(text)
            except ValidationError:
                return  # Let the SDK handle malformed structured output.
            draft.validate_sources(self.queries)
            problems = draft.claim_problems(self.results)
            if problems and len(self.usage) < self.max_turns and self.measurement_retries < 1:
                self.measurement_retries += 1
                self.checkpoints.append({'turn': len(self.usage), 'action': 'request_claim_evidence', 'problems': problems})
                raise UnverifiedClaims(json.dumps(problems))


    async def run(self, model, max_output_tokens, reasoning_effort, tracing):
        provider, model, external = model_provider(model)
        self.tracing = tracing and not external  # never export third-party runs to OpenAI tracing
        if external:
            # Open models over Chat Completions: no stored responses, truncation or encrypted reasoning.
            settings = ModelSettings(max_tokens=max_output_tokens)
        else:
            settings = ModelSettings(max_tokens=max_output_tokens, truncation="disabled", store=False,
                                     response_include=["reasoning.encrypted_content"],
                                     reasoning=Reasoning(effort=reasoning_effort) if reasoning_effort != "auto" else None)
        agent = Agent(name="Telemetry investigator", instructions=self.instructions, model=model,
                      model_settings=settings, tools=[self.tool(definition) for definition in TOOLS
                             if self.structured_queries or definition['name'] not in ('aggregate_logs', 'aggregate_metrics', 'summarize_timeseries', 'compare_log_distribution', 'compare_trace_paths')],
                      output_type=Diagnosis, reset_tool_choice=False)
        prompt = self.monitoring.incident.prompt
        while len(self.usage) < self.max_turns:
            try:
                result = await Runner.run(agent, prompt, hooks=self, max_turns=self.max_turns - len(self.usage),
                                          run_config=RunConfig(model_provider=provider,
                                                               workflow_name="Hotel reservation RCA",
                                                               tracing_disabled=not self.tracing, call_model_input_filter=self.prepare_input))
            except UnverifiedClaims as error:
                # Continue with the exact SDK input/output history, including tool
                # call IDs and encrypted reasoning. The global turn budget remains.
                prompt = [*self.transcript[1:], {'role': 'user', 'content':
                          'Claim evidence check: ' + str(error) + ' Return a revised diagnosis within the remaining budget.'}]
                continue
            self.transcript = [{"role": "system", "content": self.instructions}, *result.to_input_list()]
            if result.interruptions:
                raise RuntimeError("Investigation paused without a final diagnosis")
            report = result.final_output
            if isinstance(report, Diagnosis):
                problems = report.claim_problems(self.results)
                if problems:
                    report.leave_claims_unverified(problems)
                    self.checkpoints.append({'turn': len(self.usage), 'action': 'leave_claims_unverified', 'problems': problems})
                else:
                    self.checkpoints.append({'turn': len(self.usage), 'action': 'declared_comparisons_checked',
                                             'count': sum(c.comparison is not None for c in report.claims),
                                             'note': 'Checks only declared numerical assertions, not causal correctness or semantic agreement with prose.'})
            return report
        raise RuntimeError('No report within the shared investigation budget')
