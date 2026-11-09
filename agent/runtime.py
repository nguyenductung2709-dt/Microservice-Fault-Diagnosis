"""SDK-managed agent execution with live monitoring tools and local audit hooks."""

import asyncio
import copy
import datetime
import gzip
import json
import sys

from agents import Agent, FunctionTool, ModelSettings, Runner, RunConfig, RunHooks, get_current_trace
from agents.run import ModelInputData
from agents.models.openai_provider import OpenAIProvider
from openai.types.shared import Reasoning

from monitoring import TOOLS, BackendError, QueryResult, tool
from report import Diagnosis
from pydantic import ValidationError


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
        self.hypotheses = {}
        self.structured_queries = structured_queries
        self.finalizing = False
        self.results = {}
        self.checkpoints = []
        self.measurement_feedback = ''
        self.measurement_retries = 0

    def record_hypothesis(self, hypothesis_id, explanation, status, supporting_queries, contradicting_queries, next_measurement):
        references = supporting_queries + contradicting_queries
        if any(ref not in self.queries for ref in references):
            raise ValueError("Hypothesis references must be saved query IDs")
        if status not in ('testing', 'supported', 'rejected', 'unresolved'):
            raise ValueError('Invalid hypothesis status')
        if hypothesis_id and hypothesis_id not in self.hypotheses:
            raise ValueError('Update an existing hypothesis ID, or use empty ID to create one')
        key = hypothesis_id or f'H{len(self.hypotheses) + 1}'
        self.hypotheses[key] = dict(explanation=explanation, status=status, supporting_queries=supporting_queries,
                                    contradicting_queries=contradicting_queries, next_measurement=next_measurement)
        return QueryResult({'hypothesis_id': key, **self.hypotheses[key], 'note': 'Agent hypothesis, not independent telemetry evidence.'}, [])

    async def execute(self, name, parameters):
        try:
            if self.finalizing:
                raise ValueError('Investigation budget is exhausted; return the diagnosis from existing evidence')
            if name == 'record_hypothesis':
                result = self.record_hypothesis(**parameters)
            else:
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
            parameters, sources, reused = None, [], None
            try:
                parameters = json.loads(arguments)
                key = definition['name'] + ':' + json.dumps(parameters, sort_keys=True)
                cacheable = definition['name'] != 'record_hypothesis'
                if cacheable and key in self.cache:
                    reused, task = self.cache[key]
                    data, _, status = await task
                    self.reused_queries += 1
                    data = {'reused_query_id': reused, 'note': 'Identical query already executed. Use the original result; no new backend request.'}
                else:
                    task = asyncio.create_task(self.execute(definition['name'], parameters))
                    if cacheable:
                        self.cache[key] = (query_id, task)
                    data, sources, status = await task
                    if cacheable and status == 'error':
                        self.cache.pop(key, None)  # Transient failures may be retried.
            except (ValueError, TypeError) as error:
                data, status = {'error': str(error)}, 'error'
            visible = {'query_id': query_id, 'status': status, **data}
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
                            params_json_schema=definition['parameters'], on_invoke_tool=invoke)

    def prepare_input(self, call):
        turn = len(self.usage) + 1
        self.finalizing = turn == self.max_turns
        call.agent.model_settings.tool_choice = 'none' if self.finalizing else 'auto'
        budget = (f'\nRuntime budget: model turn {turn}/{self.max_turns}. '
                  f'{max(0, self.max_turns - turn)} turns remain after this call. ')
        if self.finalizing:
            budget += 'FINAL REPORT ONLY. Tools are disabled. Report supported findings and uncertainty from the available evidence.'
        elif turn >= self.max_turns - 2:
            budget += 'Prioritize the remaining uncertainty or finalize.'
        if self.measurement_feedback:
            budget += '\nUnverified numerical claims in the previous draft: ' + self.measurement_feedback
        if self.hypotheses:
            budget += '\nSaved hypothesis ledger: ' + json.dumps(self.hypotheses)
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
            if problems and self.max_turns - len(self.usage) >= 2 and self.measurement_retries < 2:
                self.measurement_feedback = json.dumps(problems)
                self.measurement_retries += 1
                self.checkpoints.append({'turn': len(self.usage), 'action': 'request_claim_evidence', 'problems': problems})
                raise UnverifiedClaims(self.measurement_feedback)


    async def run(self, model, max_output_tokens, reasoning_effort, tracing):
        self.tracing = tracing
        settings = ModelSettings(max_tokens=max_output_tokens, truncation="disabled", store=False,
                                 response_include=["reasoning.encrypted_content"],
                                 reasoning=Reasoning(effort=reasoning_effort) if reasoning_effort != "auto" else None)
        agent = Agent(name="Telemetry investigator", instructions=self.instructions, model=model,
                      model_settings=settings, tools=[self.tool(definition) for definition in [*TOOLS, HYPOTHESIS_TOOL]
                             if self.structured_queries or definition['name'] not in ('aggregate_logs', 'aggregate_metrics')],
                      output_type=Diagnosis, reset_tool_choice=False)
        prompt = self.monitoring.incident.prompt
        while len(self.usage) < self.max_turns:
            try:
                result = await Runner.run(agent, prompt, hooks=self, max_turns=self.max_turns - len(self.usage),
                                          run_config=RunConfig(model_provider=OpenAIProvider(use_responses=True),
                                                               workflow_name="Hotel reservation RCA",
                                                               tracing_disabled=not tracing, call_model_input_filter=self.prepare_input))
            except UnverifiedClaims as error:
                # Continue with the exact SDK input/output history, including tool
                # call IDs and encrypted reasoning. The global turn budget remains.
                prompt = [*self.transcript[1:], {'role': 'user', 'content': 'Claim evidence check: ' + str(error) +
                          ' Correct or remove these claims, or obtain the missing evidence using tools you choose. Return a revised diagnosis within the remaining budget.'}]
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



HYPOTHESIS_TOOL = tool('record_hypothesis',
    'Save/update a concise testable hypothesis, supporting and contradicting query IDs, and the next discriminating measurement. '
    'Use empty hypothesis_id to create one. This is working state, not new observational evidence.', {
    'hypothesis_id': {'type': 'string'}, 'explanation': {'type': 'string'},
    'status': {'type': 'string', 'enum': ['testing', 'supported', 'rejected', 'unresolved']},
    'supporting_queries': {'type': 'array', 'items': {'type': 'string'}},
    'contradicting_queries': {'type': 'array', 'items': {'type': 'string'}}, 'next_measurement': {'type': 'string'}})
