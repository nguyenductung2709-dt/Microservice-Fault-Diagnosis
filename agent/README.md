# Agent

An LLM agent that investigates a reported slowdown on the
[hotel reservation testbed](../hotel-reservation/). It gets a symptom and a time window,
queries Prometheus, Loki and Jaeger itself (read-only), and reports a cause with cited evidence.

```sh
.venv/bin/python -B agent/agent.py <case> --output <dir>
```

Defaults: GPT-6 Luna, 12 model turns. Use `--model` to change it (`rightnow:<model>` for
open models). API keys go in the repository `.env`.

## How it works

```mermaid
flowchart LR
    incident["Symptom +<br/>time window"] --> model["LLM"]
    model -->|tool call| tools["Tools"]
    tools <--> backends[("Prometheus<br/>Loki<br/>Jaeger")]
    tools -->|result| model
    model -->|draft report| check["Check cited<br/>numbers"]
    check -->|mismatch| model
    check --> report["Diagnosis"]
```

1. The model calls tools to explore. Each call is limited to the incident window and saved
   with a `query_id`.
2. It writes a report: is something wrong, where, why, and claims citing query IDs.
3. Every number in a claim is checked against the result it cites. On a mismatch the model
   gets one chance to fix it; otherwise the claim is dropped and the cause is reported as
   unresolved instead of guessed.

On the last turn tools are disabled, so the agent always reports with the evidence it has.

## Tools

| Tool | What it does |
|---|---|
| `query_metrics`, `query_logs` | Raw PromQL / LogQL |
| `find_traces`, `get_trace` | Sample traces and read one trace's spans |
| `discover_schema` | List metric labels, log fields, trace operations and dependencies |
| `summarize_timeseries` | A metric over consecutive time buckets |
| `aggregate_metrics`, `aggregate_logs` | Counts, rates and means per time window |
| `compare_log_distribution` | Mean, p95, p99 and traffic share per window, e.g. per route |
| `compare_dependency` | For one dependency: time per call and calls per request |
| `compare_trace_paths` | From sampled traces: calls per request and time spent inside each service |

The comparison tools compute numbers in the backend and return named windows, so claims can
cite exact values. `compare_trace_paths` tells *more calls* apart from *slower calls*, and
time *inside* a service from time waiting on what it calls.

## Output

Each run writes `diagnosis.json` (and `.md`), the full transcript, every query and its
result under `queries/`, and `metadata.json` with the model, tokens, time and a source
fingerprint.

## Evaluation

```sh
.venv/bin/python -B agent/evaluate.py run experiments/artifacts/tests/2026* --repeat 3 --output <dir>
.venv/bin/python -B agent/evaluate.py judge <dir>
.venv/bin/python -B agent/dashboard.py <dir> --output results/dashboard.html
```

`evaluate.py` runs the agent on each case without access to the answer, then scores whether
it detected the incident, found the right service, and named the right cause. Two
monitoring baselines (`baselines.py`) are scored on the same cases.

### LLM judge

The cause is free text, so an LLM judge (`judge.py`, GPT-6 Luna) grades it. The judge sees
only the expected answer and the agent's final report, never the investigation, and returns
correct or incorrect with a one-line reason.

- **Correct:** names the expected mechanism on the right component; paraphrase is fine.
- **Incorrect:** only describes the symptom ("search is slow"), says the cause is unresolved,
  blames another component, or lists several causes without committing to one.
- **Healthy controls:** correct means reporting no regression.

A human verdict in `review.json` overrides the judge. The judge is from the same model
family as the agent, which is a known limitation.
