# Hotel Reservation RCA

A local testbed for investigating microservice performance with read-only
metrics, logs and trace tools. The agent chooses hypotheses and measurements;
its report uses free-form causes with cited evidence. The original healthy,
cache-churn and database-delay cases remain regression checks. CPU throttling
and a workload-composition control provide cases outside that original pair.

## Start the testbed

Requires Docker Compose and Python 3.10+. From this directory:

```sh
docker compose --project-directory hotel-reservation build frontend
docker compose --project-directory hotel-reservation up -d --no-build
python3 -B experiments/run.py run --all --quick
```

Omit `--quick` for 120-second phases. Use `--scenario profile-cache-churn` or
`--scenario profile-db-latency` to collect one case; `--repeat 3` collects repeats. `--scenario frontend-cpu-throttle`
changes a leased frontend CPU quota; `--scenario workload-mix` changes endpoint
proportions while checking route-conditioned performance. `--baseline-seconds`
and `--recovery-seconds` allow unequal phase lengths. Scenarios carry their own request rate (15 for the dev frontend CPU case, 20 for its mild test variant, otherwise 60);
`--rps` overrides it.
The shared setup uses a two-second profile-cache lifetime and a 20 ms response-chunk
delay on the database connection. The latency fault temporarily raises that delay
to 200 ms. Rate reaches its memcached through `rate-memc-hop`, a pass-through hop with
no baseline delay, and its database through `rate-db-hop` with the same 20 ms delay. These are local experiments; no bookings are created.

### Dev and held-out test scenarios

Every fault is a latency degradation without errors or crashes: monitoring shows the
symptom, but no single alert names the cause. `run.py list` shows each scenario's fixed split.

| Split | Scenarios |
|---|---|
| dev | `healthy`, `workload-mix`, `profile-cache-churn`, `profile-db-latency`, `frontend-cpu-throttle` |
| test | `rate-cache-latency`, `rate-cache-churn`, `rate-cache-latency-decoy`, `review-decoy-control`, `profile-db-latency-mild`, `frontend-cpu-throttle-mild` |

Tune prompts and tools on dev cases only. Freeze the agent before running it on test
cases, and report test results without further tuning. Decoy scenarios throttle and load
the off-path `review` service; `review-decoy-control` has no user-facing impact and
expects a healthy classification. `--split test` collects every held-out scenario;
combine it with different `--rps`, `--baseline-seconds` and `--recovery-seconds` values
for timing variants.

After pulling these changes, rebuild the image and recreate the stack so `rate` uses the hop:
`docker compose --project-directory hotel-reservation build frontend` and then
`docker compose --project-directory hotel-reservation up -d --no-build`.

Runs go into `experiments/artifacts/`. Each contains compressed telemetry and an
incident context in `agent_input/`, plus private ground truth, validation results,
and a recovery journal in `control/`. A successful injection alone is insufficient:
validation checks actual latency, the expected evidence pattern, availability,
request success, and recovery. After an interrupted run:

```sh
python3 -B experiments/run.py recover experiments/artifacts/<run>
```

App: http://localhost:5001 · Grafana: http://localhost:3000 (`admin` / `admin`)
· Jaeger: http://localhost:16686 · Prometheus: http://localhost:9090

## Investigate through monitoring tools

Uses the OpenAI Agents SDK and an OpenAI API key. Install the pinned SDK in a
local virtual environment:

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r agent/requirements.txt
cp .env.example .env  # On a fresh checkout; put your API key in .env.
.venv/bin/python -B agent/agent.py experiments/artifacts/<run> --dry-run
.venv/bin/python -B agent/agent.py experiments/artifacts/<run>
```

Collect a case first on a fresh checkout; generated artifacts are ignored by Git.
The agent loads the repository's `.env` automatically. Existing shell variables
take precedence. `.env` is ignored by Git; `.env.example` contains no credentials.

The model starts with only the reported symptom and observation window from
`agent_input/incident.json`. It chooses queries through read-only monitoring tools:

- `query_metrics`: native PromQL queries against Prometheus.
- `query_logs`: native LogQL queries, including numeric aggregations, against Loki.
- `find_traces`: search Jaeger by service, operation, time and minimum duration.
- `get_trace`: inspect a trace's spans, parents, durations and tags, with pagination.
- `discover_schema`: inspect exact metric labels, log fields/events, trace operations, and dependency/parent-RPC scopes.
- `aggregate_logs`: compare population counts, sums, or means across chosen time windows.
- `aggregate_metrics`: compare counter increases/rates or weighted duration means.
- `compare_log_distribution`: compare numeric log means, p95/p99, counts, and fractions above a fixed threshold. Optional `group_by` returns traffic shares and within-group latency over identical windows; combined means are count-weighted, and group quantiles are never averaged. Empty `windows` defaults to six consecutive buckets for initial triage; explicit windows remain available for follow-up.
- `summarize_timeseries`: inspect a selected metric across consecutive buckets, optionally grouped by observed labels.
- `compare_dependency`: compare duration per operation and operations per incoming RPC over the same windows.

Schema discovery distinguishes indexed Loki labels from fields extracted with `| json`.
Structured log aggregations check fields/events against a sampled schema and return
useful errors for unobserved names; native queries remain available for rare events.
Metric family discovery falls back to `_count` series when the base histogram has
no series of its own. Duration comparisons normalize supplied `_sum`/`_count` names
to the base histogram and reject filters on unobserved metric labels. Duration means divide aggregate duration sums by observation
counts; log means group observations before averaging.

Aggregation `windows: []` summarizes the whole observation interval. The agent
chooses explicit intervals for comparisons; the tools assume no baseline or fault
phase boundaries. Explicit comparison windows
must cover at least one second; boundaries are rounded inward to millisecond precision,
so microsecond incident timestamps work without querying outside the supplied window. Backend range semantics are
`(start, end]`. Missing/nonfinite values stay `null`; they are not replaced by zero.
Empty metric/log queries or an empty trace service discover available names.
`summarize_timeseries` returns 2-24 consecutive buckets and group labels, with
counter increases/rates, weighted histogram duration means, or gauge means.
Choose a resolution that includes at least two scrapes per counter bucket.
Missing values stay unknown; result limits and backend warnings remain visible.
Numerical comparisons must use windows from the same group. Histogram labels
can differ from request-counter labels; use log queries when the requested
dimension is unavailable on a metric. Buckets do not identify incident phases.
Queries stay within the incident window; results have size limits and explicit
partial-result indicators. Range functions can use history before evaluation times.
Limited log and trace samples cannot establish population counts.

Default endpoints are Prometheus `http://127.0.0.1:9090`, Loki
`http://127.0.0.1:3100`, and Jaeger `http://127.0.0.1:16686`. Override them with
`PROMETHEUS_URL`, `LOKI_URL`, `JAEGER_URL`, or the corresponding CLI flags.
The testbed must be running and retain the requested time window. Compressed
exports remain experiment archives; the agent does not read them as a fallback.

Each tool response returns a citation ID such as `[query:1]`. Under
`<case>/diagnoses/<timestamp>/`, the agent saves `diagnosis.md`, the conversation,
timing, token usage, `diagnosis.json`, and query metadata. `queries/query-0001.json.gz` stores the
exact query arguments, visible result and native backend responses. Citation
validation checks that query IDs exist and that observations/inferences have
successful telemetry sources; it does not verify causal correctness. Claims are
stored separately as observations, inferences, or limitations for review.

The runtime exposes telemetry tools without mandatory hypothesis ledgers or
per-query assessments. The agent can revise explanations and query freely until
the final turn. Tool receipts retain evidence metadata distinguishing schema
catalogs, sampled examples, and population measurements. Dependency discovery
returns scope IDs; `compare_dependency` resolves an ID into exact labels and
measures both operation duration and operations per incoming parent RPC.

Numerical comparisons are checked when a report is returned. These checks verify
source availability, fields, windows and arithmetic; they do not certify causal
correctness. The agent must explain competing mechanisms and uncertainty in its
report. No machine-validated causal-test certificate is required.

Identical successful queries reuse their original result and provenance; failures
can be retried. Query caching lasts for one investigation.

Investigation guidance asks for population behavior over time and relevant
request dimensions before deciding whether the symptom is supported. Healthy
requires evidence of normal performance for that symptom; successful requests
and isolated normal traces alone do not rule out latency incidents. Missing
coverage or a missing reference should lead to inconclusive. These are model
instructions, not an automatic semantic validator of the classification.

Dependency metrics come from the shared `StartDependency` wrapper, independent of
trace sampling. `dependency_operation_duration_seconds` exports count/sum/buckets
with service, dependency, operation, outcome, and parent RPC service/method labels.
No request payloads, hotel IDs, or trace IDs are metric labels. Parent RPC labels
match the incoming request counter used to calculate operations per request.
Rebuild the image and collect fresh cases after adding these metrics; old windows
cannot provide measurements that were never recorded.

`compare_dependency` is an optional measurement tool, useful for some hypotheses.
The report has no fixed cause taxonomy or mandatory dependency scope. Qualitative
causes can be supported by relevant logs and traces without dependency metrics.

Numerical change/stability claims attach a `comparison` to that claim: query ID,
quantity, source window labels or sample timestamps, and direction. Validation
checks those assertions only. It supports numeric aggregates and single native
series; dependency duration/work quantities require corresponding population
measurements with adequate coverage. It checks chronology, missing data,
truncation and declared numerical direction. There is no universal 1.5x rule.
Unchanged assertions use an explicit relative tolerance. These checks establish
arithmetic consistency, not materiality, causal truth, or semantic agreement
between prose and the declared assertion.

Numerical results expose `comparison_fields` with exact field names and native
units. Copy these into claim comparisons; a displayed conversion to milliseconds
does not rename a source field. Empty operation searches return exact available
trace operation names, and empty local dependency catalogs expose other observed
services. Dependency scopes are checked before population measurements.

A failed assertion returns feedback within the existing turn budget; the agent
can revise/remove it or select another query. At budget exhaustion, failed
claims become limitations, supported observations remain, and the cause is left
unresolved. `checkpoints.json` records these decisions. Successful validation of
numerical claims does not validate unannotated or qualitative claims.
Only the last model turn disables tools. There is no forced planning or draft
turn. One numerical-repair response is allowed within the same total budget.

Each run saves an `agent-source.json.gz` snapshot and hashes for the implementation
and prompt. Evaluations freeze that same snapshot before launching cases and
report source mismatches. This makes prompt/tool changes during evaluation visible.

The default model is `gpt-6-luna`; override it with `--model` or
`OPENAI_DEFAULT_MODEL`. Investigations use medium reasoning and at most 12 model
turns, including numerical repair and the final report. `--max-turns` can
reduce the budget to 2-12 turns; `--reasoning-effort` selects reasoning effort.
Use `--reasoning-effort auto` for models that do not accept
a reasoning setting. `--max-turns` limits SDK model turns. The final turn disables tools and asks for a
report, including an inconclusive result when needed. Transport, validation, or
model failures retain the audit without publishing a diagnosis. `--max-output-tokens` defaults to 16384 per
call, including reasoning, and `--verbose` prints tool queries and results.

The SDK runs the tool loop through the Responses API and exports traces by
default. The symptom, time window, and selected tool results are sent to OpenAI.
Use `--no-tracing` to disable SDK trace export while keeping the local audit.
Dry runs check the three monitoring APIs without calling OpenAI.
The model has no file or shell tool and cannot read private control files.

## Compare investigations

Run repeated cases with the configured model. `--compare-native` disables only the
structured aggregation helpers in the comparison group; schema discovery,
report validation and the turn budget remain the same.

```sh
.venv/bin/python -B agent/evaluate.py run \
  experiments/artifacts/examples/healthy \
  experiments/artifacts/examples/cache-churn \
  experiments/artifacts/examples/database-latency \
  --repeat 2 --compare-native --output experiments/artifacts/evaluations/comparison
```

Use `--baseline-ref bd9a251` to compare against the committed guided workflow
with the same model and turn budget. The evaluator copies the committed agent to
a temporary directory and saves its source; it does not switch the working tree.
`--compare-native` separately disables `aggregate_logs`, `aggregate_metrics`, and
`summarize_timeseries`, and `compare_log_distribution`; dependency measurements remain available.
Use `--baseline-snapshot <evaluation>/frozen-agent.json.gz` instead of a Git
reference to replay an exact saved implementation. The evaluator verifies its
source hash. `--reasoning-effort` applies the same setting to both variants;
model, turn budget, and reasoning settings are retained in run metadata.

The evaluator launches separate agent processes and reads private ground truth
only after they finish. `summary.json` reports completion, incident classification,
query errors and tokens. Incident detection, service localization, and mechanism
correctness are scored separately. Healthy controls are excluded from the fault
mechanism score. Review localization, mechanisms and individual claims in `review.json`:
set `localization_correct` and `mechanism_correct` to true/false and `unsupported_claim_indices` to a list of
zero-based claim indices (`[]` means reviewed with none unsupported). Unreviewed
values stay `null`, never a pass. Recompute with:

```sh
.venv/bin/python -B agent/evaluate.py summarize experiments/artifacts/evaluations/comparison
```

### Automatic scoring and monitoring baselines

`summarize` also reports `by_split`: dev and test results per group. Localization is scored by
rule: the first application service named in `localized_service` must own the injected component
(service level), and naming the component itself counts at component level. Fault mechanisms use
human review where present and otherwise an LLM judge:

```sh
.venv/bin/python -B agent/evaluate.py judge experiments/artifacts/evaluations/comparison --judge-model <model>
```

The judge sees only the expected answer and the final diagnosis. `judge_human_agreement` counts how
often it agrees with human review on runs that have both; check it before relying on judged scores.

The same summary adds three deterministic monitoring baselines (`agent/baselines.py`), computed from
each case's exported metrics and incident window only:

- `monitor-anomaly`: the service whose own server latency rose the most (APM-style ranking).
- `monitor-alerts`: static alert rules (errors, CPU throttling above 10%, doubled service or dependency
  latency, tripled dependency work); the loudest non-entrypoint alert names the cause.
- `monitor-correlation`: anomalous signals ranked by correlation with entrypoint latency; the top
  signal's type gives the mechanism (dependency latency, work amplification or CPU throttling).

Baseline thresholds are fixed, conventional values checked on dev cases only. Run them alone with
`.venv/bin/python -B agent/baselines.py <case>... --output answers.json`.

Healthy and workload-mix controls must also pass route-level coverage, mean and tail-latency checks
during the changed mix and recovery. If a later dataset review finds an invalid
case, save the reason and `passed: false` in `control/validation-audit.json`.
The evaluator excludes it from accuracy denominators while preserving the
original validation result, labels, and model reports. An audit cannot make an
originally failed case eligible.

Repeated historical windows measure run variability. Fresh cases with different
fault strengths/timings are still needed to evaluate generalization.

## Results dashboard and live demo

Build an interactive results page from the test-set evaluation: the headline result,
agent vs monitoring methods with 95% ranges, a per-problem matrix, the held-out
collection check, every agent miss with the judge's reason, and a replay of every run:

```sh
.venv/bin/python -B agent/dashboard.py experiments/artifacts/evaluations/test-set \
    --models $(/bin/ls -d experiments/artifacts/evaluations/model-*) --output results/dashboard.html
open results/dashboard.html
```

The test set (`experiments/artifacts/tests/`, 35 validated cases from test collections 1-4)
is evaluated with `agent/evaluate.py run experiments/artifacts/tests/2026* --repeat 3`. Costs use `agent/model_prices.json` (USD per million tokens);
models without prices show exact token counts only. The replay shows the agent's input,
each query with a result preview, and the final diagnosis; model reasoning is stored
encrypted and is not shown.

For a live demo, give the agent a symptom and watch it investigate:

```sh
.venv/bin/python -m pip install -r demo/requirements.txt
.venv/bin/python -m streamlit run demo/app.py
```

Pick a model in the sidebar (GPT-6 Luna is the evaluated configuration; GPT-6 Sol and the
RightNow AI open models are for comparison), then a recorded incident (its injected cause is revealed only after the run, next to what
the alert-rule and correlation baselines concluded), replay a saved run instantly, or enter
a custom symptom for the last N minutes of live testbed traffic. The app runs the unchanged
agent as a subprocess and saves each run's full audit under `experiments/artifacts/demo/`.
Cases are listed by fault, strength, timing and the agent's evaluation record; the sidebar's blind mode hides fault names if the audience should guess first.

Jaeger and Loki keep 7 days, so a live run needs a recent window; the demo marks older cases
as expired. Before a presentation, record fresh demo incidents (about 7 minutes each) and run
one rehearsal so a saved run is ready as an instant fallback:

```sh
demo/prepare_cases.sh            # duplicate calls + slow code in geo, into experiments/artifacts/demo-cases/
```

Prefer full-strength faults for live runs: mild variants sit close to normal variation, and
the agent can reasonably call them healthy on a given run.

## Code and checks

- `hotel-reservation/`: Go application, observability, and Docker configuration.
- `experiments/`: workload, reversible faults, validation, and compressed export.
- `agent/`: one Agents SDK agent, monitoring API tools, and query auditing.
- `tests/agent/` and `tests/experiments/`: Python tests, separate from application code.

```sh
.venv/bin/python -B -m unittest discover -s tests -t .
```

For one suite, use `-s tests/agent -t .` or `-s tests/experiments -t .`.
Go package tests use the standard adjacent `_test.go` layout and run with `go test`.

Go dependencies are vendored for reproducible builds. Application code is based
on DeathStarBench; see [LICENSE](hotel-reservation/LICENSE).
