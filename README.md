# Hotel Reservation RCA

A local testbed for diagnosing microservice latency. Three cases share the same
five-location search workload: healthy, profile-cache churn, and a slow database
path. The question is whether requests slow down because they make **more database
reads** or because **individual reads become slower**.

## Start the testbed

Requires Docker Compose and Python 3.10+. From this directory:

```sh
docker compose --project-directory hotel-reservation build frontend
docker compose --project-directory hotel-reservation up -d --no-build
python3 -B experiments/run.py run --all --quick
```

Omit `--quick` for 120-second phases. Use `--scenario profile-cache-churn` or
`--scenario profile-db-latency` to collect one case; `--repeat 3` collects repeats.
The shared setup uses a two-second profile-cache lifetime and a 20 ms response-chunk
delay on the database connection. The latency fault temporarily raises that delay
to 200 ms. These are local experiments; no bookings are created.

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
- `compare_dependency`: compare duration per operation and operations per incoming RPC over the same windows.

Schema discovery distinguishes indexed Loki labels from fields extracted with `| json`.
Structured log aggregations check fields/events against a sampled schema and return
useful errors for unobserved names; native queries remain available for rare events.
Metric family discovery falls back to `_count` series when the base histogram has
no series of its own. Duration comparisons normalize supplied `_sum`/`_count` names
to the base histogram and reject filters on unobserved metric labels. Duration means divide aggregate duration sums by observation
counts; log means group observations before averaging.

Comparison `windows: []` selects equal early/middle/late slices of the supplied
observation interval, without private fault timestamps. Explicit comparison windows
must cover at least one second; boundaries are rounded inward to millisecond precision,
so microsecond incident timestamps work without querying outside the supplied window. Backend range semantics are
`(start, end]`. Missing/nonfinite values stay `null`; they are not replaced by zero.
Empty metric/log queries or an empty trace service discover available names.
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

`record_hypothesis` maintains a small working ledger in `hypotheses.json`. If the
agent has not started one by turn five, the runtime requests that checkpoint.
Hypothesis entries cannot independently support factual report claims. Identical
successful queries reuse their original result and provenance; failures can be
retried. Query caching lasts for one investigation.

Dependency metrics come from the shared `StartDependency` wrapper, independent of
trace sampling. `dependency_operation_duration_seconds` exports count/sum/buckets
with service, dependency, operation, outcome, and parent RPC service/method labels.
No request payloads, hotel IDs, or trace IDs are metric labels. Parent RPC labels
match the incoming request counter used to calculate operations per request.
Rebuild the image and collect fresh cases after adding these metrics; old windows
cannot provide measurements that were never recorded.

When inspected traces expose a dominant instrumented dependency, the runtime
requests a comparison checkpoint. A degraded report identifies its exact operation
and parent RPC scope, cites the comparison query, and selects two chronological,
disjoint windows. Each needs at least five operations and ten parent requests.
A claimed latency/work increase must agree with the measured ratio (a conservative
1.5x consistency threshold, not a statistical significance test or a root-cause
classifier). Missing or contradictory evidence triggers up to two measurement
requests within the original turn budget. At budget exhaustion, the report keeps
the degradation finding, marks the mechanism unresolved, and removes unsupported
causal inferences. `checkpoints.json` records these decisions. The model still
chooses the scope/windows and interprets the evidence; no fault labels enter this
process. Measurements cannot distinguish database execution from network delay.


The default model is `gpt-5.4-mini`; override it with `--model` or
`OPENAI_DEFAULT_MODEL`. Use `--reasoning-effort auto` for models that do not accept
a reasoning setting. `--max-turns` limits SDK model turns. The final turn disables tools and asks for a
report, including an inconclusive result when needed. Transport, validation, or
model failures retain the audit without publishing a diagnosis. `--max-output-tokens` defaults to 8192 per
call, including reasoning, and `--verbose` prints tool queries and results.

The SDK runs the tool loop through the Responses API and exports traces by
default. The symptom, time window, and selected tool results are sent to OpenAI.
Use `--no-tracing` to disable SDK trace export while keeping the local audit.
Dry runs check the three monitoring APIs without calling OpenAI.
The model has no file or shell tool and cannot read private control files.

## Compare investigations

Run repeated cases with the mini model. `--compare-native` disables only the
structured aggregation helpers in the comparison group; schema discovery,
hypothesis tracking, report validation and the turn budget remain the same.

```sh
.venv/bin/python -B agent/evaluate.py run \
  experiments/artifacts/examples/healthy \
  experiments/artifacts/examples/cache-churn \
  experiments/artifacts/examples/database-latency \
  --repeat 2 --compare-native --output experiments/artifacts/evaluations/comparison
```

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

Repeated historical windows measure run variability. Fresh cases with different
fault strengths/timings are still needed to evaluate generalization.

## Code and checks

- `hotel-reservation/`: Go application, observability, and Docker configuration.
- `experiments/`: workload, reversible faults, validation, and compressed export.
- `agent/`: one Agents SDK agent, monitoring API tools, and query auditing.

```sh
.venv/bin/python -B -m unittest discover -s agent -p 'test_*.py'
.venv/bin/python -B -m unittest discover -s experiments -p 'test_*.py'
```

Go dependencies are vendored for reproducible builds. Application code is based
on DeathStarBench; see [LICENSE](hotel-reservation/LICENSE).
