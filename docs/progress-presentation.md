# Progress presentation: demo checklist

**Message:** I built an instrumented microservice testbed, controlled failure
experiments, and a local LLM agent that investigates exported telemetry.

| Show | Time | Point to make |
| --- | --- | --- |
| Application and telemetry | 3 min | Requests produce correlated logs, traces, and metrics |
| Controlled failure | 2 min | Known faults provide ground truth for evaluation |
| Agent conversation and report | 3 min | The model chooses evidence tools and proposes a cited cause |
| Results and next work | 1 min | The pipeline works; diagnosis reliability still needs improvement |

## 1. Start the stack

From the repository root, enter `hotel-reservation/`. All shell commands below
assume that directory. Docker and Ollama must be running for their respective demos.

```sh
cd hotel-reservation
docker compose build frontend
docker compose up -d --no-build
docker compose ps
```

Open Grafana: **http://localhost:3000**, login **admin / admin** unless changed.
Use **Explore**, select the data source, switch the query editor to **Code** where
available, and set **Last 15 minutes**. Refresh after generating traffic; allow
20–30 seconds for discovery, scraping, and ingestion. These are the default ports.

## 2. Send requests that exercise all ten application services

Define this shell function, then call it. It prints HTTP status codes; add `-i`
and remove `-o /dev/null` from a curl command if you want to show its response body.

```sh
demo_requests() {
  curl -sS --max-time 10 -o /dev/null -w 'hotels: %{http_code}\n' \
    'http://localhost:5001/hotels?inDate=2015-04-09&outDate=2015-04-10&lat=37.7867&lon=-122.4112&number=1'
  curl -sS --max-time 10 -o /dev/null -w 'restaurants: %{http_code}\n' \
    -d 'username=Cornell_30&password=0000000000&hotelId=1' \
    http://localhost:5001/restaurants
  curl -sS --max-time 10 -o /dev/null -w 'reviews: %{http_code}\n' \
    -d 'username=Cornell_30&password=0000000000&hotelId=1' \
    http://localhost:5001/review
  curl -sS --max-time 10 -o /dev/null -w 'recommendations: %{http_code}\n' \
    'http://localhost:5001/recommendations?lat=37.7867&lon=-122.4112&require=price'
}
demo_requests
```

| Request | Application services exercised in a healthy stack |
| --- | --- |
| `GET /hotels` | frontend → search → geo/rate; frontend → reservation and profile |
| `POST /restaurants` | frontend → user and attractions |
| `POST /review` | frontend → user and review |
| `GET /recommendations` | frontend → recommendation and profile |

Together these cover ten services without creating bookings. Repeating requests
may hit caches, so database spans need not appear in every trace. No single
request exercises every service, database operation, or failure condition.

For visible rate/latency graphs, generate about a minute of traffic:

```sh
for i in {1..30}; do demo_requests; sleep 2; done
```

## 3. Show logs in Grafana → Explore → Loki

Paste one query at a time. Expand a log entry to show its JSON fields.

**All collected application and infrastructure logs:**

```logql
{job="hotel-reservation"}
```

**Hotel-search completion logs:** show status, duration, and trace ID.

```logql
{job="hotel-reservation", service_name="frontend"} | json | event="http.request.completed" | http_route="/hotels"
```

**Application warnings/errors:** a healthy run may return none.

```logql
{job="hotel-reservation", service_type="application"} | json | level=~"warn|warning|error|fatal"
```

**Profile-cache failures and observed fallback:** use during the cache experiment.

```logql
{job="hotel-reservation", service_name="profile"} | json | event="dependency.failed" | dependency_name="memcached-profile" | fallback="true"
```

**Database and cache infrastructure logs:**

```logql
{job="hotel-reservation", service_type=~"mongodb|memcached"}
```

`| json` converts dotted field names: `http.route` → `http_route`,
`dependency.name` → `dependency_name`. Filter a particular Compose deployment by
adding `compose_project="YOUR_PROJECT"` inside the selector. Query syntax follows
[Grafana's LogQL documentation](https://grafana.com/docs/loki/latest/query/log_queries/).

## 4. Follow one request from logs to its trace

Send a request with a unique, known trace ID:

```sh
RCA_TRACE_ID=$(python3 -c 'import secrets; print(secrets.token_hex(16))')
curl -sS --max-time 10 -o /dev/null -w 'hotels: %{http_code}\n' \
  -H "traceparent: 00-${RCA_TRACE_ID}-2222222222222222-01" \
  'http://localhost:5001/hotels?inDate=2015-04-09&outDate=2015-04-10&lat=37.7867&lon=-122.4112&number=1'
printf 'Trace ID: %s\n' "$RCA_TRACE_ID"
```

Replace `PASTE_TRACE_ID` with the printed value in Loki:

```logql
{job="hotel-reservation"} |= "PASTE_TRACE_ID"
```

Expand a matching JSON log and click its **TraceID** derived-field link. The Loki
source is configured to open that trace in Jaeger. Alternatively, open
`http://localhost:16686/trace/PASTE_TRACE_ID` with the actual ID.

Show the **frontend root span**, **downstream service spans**, **durations**, and
**dependency/error tags**. Say: “The shared trace ID connects events across
services; the span tree shows where time and failures occurred.” Wait and retry
if export has not completed. An incoming trace parent can be absent from the export.

## 5. Show metrics in Grafana → Explore → Prometheus

Paste one query at a time and use the graph view for changes over time.

**Scrape availability:** expect ten application targets with value 1 when healthy.

```promql
up{job="hotel-reservation"}
```

**HTTP request rate by route and status:**

```promql
sum by (http_route, http_response_status_code) (rate(http_server_request_count_total{service_name="frontend"}[2m]))
```

**Frontend HTTP 5xx errors in the last two minutes:**

```promql
sum(increase(http_server_request_count_total{service_name="frontend",http_response_status_code=~"5.."}[2m]))
```

**Estimated frontend p95 request duration, milliseconds:**

```promql
1000 * histogram_quantile(0.95, sum by (le) (rate(http_server_request_duration_seconds_bucket{service_name="frontend"}[2m])))
```

**gRPC traffic across services:**

```promql
sum by (service_name) (rate(rpc_server_call_count_total{job="hotel-reservation"}[2m]))
```

**Frontend CPU throttling:** use during the CPU-contention experiment.

```promql
rate(cgroup_cpu_throttled_seconds_total{service_name="frontend"}[2m])
```

The CPU experiment also exposes
`cgroup_cpu_limit_cores{service_name="frontend"}` at **0.25**; an unlimited quota
omits this metric. `up` identifies targets by `instance`, such as `rate:9464`.
The exported HTTP duration histogram lacks `http_route`, so its p95 above combines
routes. Rates need multiple scrapes; no traffic can give an empty/NaN percentile.
A missing 5xx series can mean no failures have been recorded. Histogram p95 is an
estimate. See [Prometheus function semantics](https://prometheus.io/docs/prometheus/latest/querying/functions/).

## 6. Demonstrate one controlled failure

Start this **before presenting**; default collection takes roughly 6½ minutes.
It generates traffic, records a baseline, stops the profile cache, restores it,
and exports evidence. Avoid running another experiment concurrently.

```sh
python3 ../experiments/run.py run --scenario profile-cache-outage
```

During the incident, show the cache-failure Loki query, failed frontend requests,
and a related trace. HTTP errors depend on observed fallback and timeouts.
If an interrupted experiment fails to recover, use its printed run path:
`python3 ../experiments/run.py recover ../experiments/artifacts/<run>`.

For the saved case, use an absolute Grafana time range covering
**2026-11-01 21:37:40–21:39:00 UTC**. Select UTC in the time picker, or convert to
local time; on the presentation date Helsinki is UTC+2. Backend history must still
be retained. The exported JSON remains usable if backend history is unavailable.

## 7. Show the agent and its result

Run on saved evidence, independently of the live stack:

```sh
python3 ../agent/agent.py ../experiments/artifacts/20261101T213737Z-091d94e894137fae39353c7b \
  --provider ollama --model qwen3:14b --verbose
```

This case took about six minutes in recent runs. Run it before the main
presentation, then open `diagnosis.md` and `transcript.json` in the generated
`experiments/artifacts/<run>/diagnoses/<timestamp>/` directory at the repository
root. These files are local and ignored by Git.

Explain: **symptoms + overview → model tool request → Python returns evidence →
next model call → validation → report**. Each call receives the previous
conversation. The default ceiling is 12 calls; an accepted diagnosis stops early.

Show this chain in the report:

- `logs.json:324`: cache failure with `fallback: true`.
- `traces.json:396`: cache-get connect timeout, about 2 seconds.
- `traces.json:404`: hotel request returned 500 after about 3 seconds.
- Conclusion: **memcached-profile**, unresponsive dependency.

Then reveal the separate
[ground truth](../experiments/artifacts/20261101T213737Z-091d94e894137fae39353c7b/control/ground_truth.json).
The agent never receives that file. Its checks establish inspection/reference
requirements, not causal correctness; the exact Docker action remains unproven
from application telemetry alone.

## 8. Close with progress and next steps

| Completed | Evidence |
| --- | --- |
| Instrumented existing Go application and observability stack | Correlated metrics, logs, and traces |
| Five scenarios: healthy, cache outage, rate stall, database outage, CPU contention | 20 saved bundles, all passing runner validation; 20-second phases |
| Local Qwen agent, evidence tools, report checks, and audit output | Two recent runs of the same cache case identified the expected component in 11 calls each |
| Python implementation checks | 59 offline tests pass |

**Limits:** short cases from one application; earlier broader testing had mixed
results, especially rate stalls, CPU contention, and healthy conclusions. Passing
runner validation or unit tests is not an accuracy score. The model is not fine-tuned.

**Next:** retain a repeatable benchmark, improve resource/dependency evidence
selection, and compare configurations/models using the same cases and grading.
