"""LLM judgement of free-text mechanisms against private ground truth.

The judge sees only the expected answer and the final diagnosis, never the
investigation. It approximates human review; report its agreement with the
human-reviewed subset, and let human review override it.
"""

import json

RUBRIC = """You grade a root-cause diagnosis of a microservice latency incident against the known injected cause.

Decide whether the diagnosis identifies the SAME causal mechanism as the expected answer.
- correct: it names the expected mechanism and places it on the expected component or its owning service.
  Paraphrase is fine (for example "cache entries keep being invalidated, causing database reads" matches cache churn).
- incorrect: it names a different mechanism, only describes the symptom (for example "requests are slower" or
  "the profile service is slow"), says the cause is unresolved, blames a different component, or lists several
  candidate causes without committing to the expected one.
For controls without a fault, correct means the diagnosis says there is no regression and, when the expected answer
names a benign explanation (such as a traffic-mix shift), attributes the observations to it.
Leaving open WHY the mechanism started (for example what invalidated a cache or why a dependency slowed) is fine
when the mechanism itself is identified. For cache problems, stating that lookups miss the cache and fall back to
(or refill from) the database IS the mechanism; what removed the entries is the trigger and may stay open.
Likewise, for delay inside a component, stating that requests WAIT inside it, with its CPU not saturated or throttled
and its dependencies not slower, IS the mechanism; which lock or resource they wait on may stay open. It is still
incorrect if the diagnosis leaves waiting versus extra computation or CPU starvation undecided.
Grade only what the diagnosis claims. Do not reward or penalize evidence quality or writing style."""

SCHEMA = {'type': 'object', 'additionalProperties': False, 'required': ['mechanism_correct', 'rationale'],
          'properties': {'mechanism_correct': {'type': 'boolean'}, 'rationale': {'type': 'string'}}}


def judge_prompt(expected, report):
    shown = {key: report.get(key) for key in ('classification', 'summary', 'mechanism', 'localized_service', 'alternatives')}
    return (f'Expected answer:\n{json.dumps(expected, indent=2)}\n\n'
            f'Diagnosis to grade:\n{json.dumps(shown, indent=2)}')


def judge(client, model, expected, report):
    response = client.responses.create(
        model=model, instructions=RUBRIC, input=judge_prompt(expected, report), store=False,
        text={'format': {'type': 'json_schema', 'name': 'mechanism_judgement', 'schema': SCHEMA, 'strict': True}})
    result = json.loads(response.output_text)
    if type(result.get('mechanism_correct')) is not bool:
        raise ValueError('Judge returned no boolean mechanism_correct')
    return {'mechanism_correct': result['mechanism_correct'], 'rationale': result['rationale'], 'model': model}
