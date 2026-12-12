# LLM Agents for Root Cause Analysis in Microservices

An LLM agent that investigates performance problems in a microservice system. Given only a
symptom ("requests to `/hotels` appeared slower") and a time window, it queries metrics, logs
and traces on its own and reports the root cause, backed by cited evidence.

## 1. Topic and research questions

**Topic: LLM agents for root cause analysis (RCA) in microservice applications.**

In a microservice application, a single user request can pass through multiple services, caches, and databases. Therefore, when it slows down, the cause can be almost anywhere. Monitoring can handle outright failures, such as a crashed service or an error spike, well. However, subtle performance faults are more difficult to diagnose and can be missed by monitoring alerts. For example, when the latency for a user request rises, but no alert says *why*, an engineer has to dig through dashboards, logs, and traces to find the root cause, which is very time-consuming and inefficient. Therefore, I want to investigate and build LLM agents that can query monitoring metrics, reason, and automate the investigation.

**Research questions**

- **RQ1:** Given only a symptom, can an LLM agent with read-only access to metrics, logs and
  traces identify the root cause (service and mechanism) of performance faults that standard
  monitoring cannot name, without raising false alarms on healthy systems?
- **RQ2:** How much does the agent's performance depend on the LLM?

## 2. Approach

```mermaid
flowchart LR
    app["<b>Microservice testbed</b><br/>an app I can<br/>break on purpose"]
    mon["<b>Monitoring</b><br/>metrics, logs<br/>and traces"]
    exp["<b>Experiments</b><br/>inject faults, record<br/>incidents with known cause"]
    agent["<b>RCA agent</b><br/>investigates from<br/>the symptom only"]
    eval["<b>Evaluation</b><br/>vs. monitoring baselines<br/>and across LLMs"]
    app --> mon --> exp --> agent --> eval
```

I run a microservice application with the standard monitoring stack including metrics, logs, and traces. I then inject subtle faults while traffic is running and record each incident together with its true cause. The agent investigates every incident without seeing that answer. I develop the agent on one set of incidents, freeze it, and score it on separately recorded ones, against standard monitoring methods and with different LLMs.

## 3. Implementation

```mermaid
flowchart LR
    subgraph exp["Experiment runner"]
        traffic["Traffic generator<br/>60 req/s"]
        faults["Fault injector"]
    end
    subgraph app["Testbed (Docker Compose)"]
        svc["Hotel reservation<br/>Go services, MongoDB,<br/>memcached"]
    end
    subgraph obs["Monitoring"]
        prom[("Prometheus")]
        loki[("Loki")]
        jaeger[("Jaeger")]
    end
    traffic --> svc
    faults --> svc
    svc --> prom & loki & jaeger
    obs -->|read-only queries| agent["RCA agent"]
    agent --> report["Diagnosis"]
    report --> score["Scoring<br/>vs. ground truth"]
    faults -.->|ground truth| score
```

### Testbed ([`hotel-reservation/`](hotel-reservation/))

The hotel reservation app from DeathStarBench: Go services over gRPC with MongoDB and memcached, run with Docker Compose. I added two fault hooks: TCP proxies on database and cache links, and policy files the services read at runtime.

```mermaid
flowchart LR
    client(["Client"]) -->|HTTP| frontend

    subgraph services["Services (gRPC)"]
        frontend --> search & reservation & profile & recommendation & user & review & attractions
        search --> geo & rate
    end

    subgraph data["Datastores"]
        mgeo[("mongodb-geo")]
        crate[("memcached-rate")]
        mrate[("mongodb-rate")]
        cprofile[("memcached-profile")]
        mprofile[("mongodb-profile")]
        cres[("memcached-reserve")]
        mres[("mongodb-reservation")]
        others[("mongodb / memcached for<br/>recommendation, user,<br/>review, attractions")]
    end

    geo --> mgeo
    rate -->|rate-memc-hop| crate
    rate -->|rate-db-hop| mrate
    profile --> cprofile
    profile -->|profile-db-hop| mprofile
    reservation --> cres & mres
    recommendation & user & review & attractions --> others
```

### Monitoring

I instrumented every service with OpenTelemetry. Traces go to Jaeger,
metrics are scraped by Prometheus, and JSON logs are shipped by Alloy to Loki. The agent
queries these three backends read-only; Grafana is there for humans.

```mermaid
flowchart LR
    services["All services"] -->|traces, OTLP| jaeger
    services -->|metrics, scraped| prometheus
    services -->|JSON logs| alloy["Alloy"] --> loki
    subgraph backends["Monitoring backends"]
        jaeger[("Jaeger")]
        prometheus[("Prometheus")]
        loki[("Loki")]
    end
    backends -->|read-only| agent["RCA agent"]
    backends --> grafana["Grafana"]
```

### Incidents ([`experiments/`](experiments/))

Each recording runs 2 min of normal traffic, 2 min with a fault and 2 min of recovery, then exports the telemetry and checks that the fault had the intended effect. Faults expire on their own, so nothing is left broken.

| Fault | What happens |
|---|---|
| Database / cache latency | a link to a datastore gets slower |
| Cache churn | cached entries keep getting deleted, so reads go to the database |
| CPU limit | a service is given too little CPU |
| Duplicate calls | a service calls its dependency several times per request |
| Lock contention | requests wait on a lock held for longer |
| Extra computation | a service does unnecessary CPU work per request |
| Decoy and healthy controls | a fault on an unused service, no fault, or a traffic-mix change; the right answer is "nothing is wrong" |

### Agent ([`agent/`](agent/))

An LLM in a tool-calling loop with 11 read-only tools. Every call is limited to the incident's time window and saved with a query ID:

| Type | Tool | Backend | What it does |
|---|---|---|---|
| **Discover** | `discover_schema` | all | List metric labels, log fields, trace operations and dependencies |
| **Query** (raw data) | `query_metrics` | Prometheus | Run a raw PromQL query |
| | `query_logs` | Loki | Run a raw LogQL query |
| | `find_traces` | Jaeger | Search traces by service, operation and minimum duration |
| | `get_trace` | Jaeger | Read one trace's spans, durations and tags |
| **Aggregate** | `summarize_timeseries` | Prometheus | Show a metric over consecutive time buckets, to see when it changed |
| | `aggregate_metrics` | Prometheus | Counter increases, rates and mean durations per time window |
| | `aggregate_logs` | Loki | Counts, sums and means of log events per time window |
| **Compare** (normal vs. incident) | `compare_log_distribution` | Loki | Mean, p95, p99 and traffic share per window, e.g. per route |
| | `compare_dependency` | Prometheus | For one dependency: time per call and calls per request |
| | `compare_trace_paths` | Jaeger | Calls per request and time spent inside each service |

The Compare tools do the arithmetic for the agent: they return finished numbers for the
normal period and the incident side by side, so the agent doesn't have to calculate them.

A run works like this:

- The agent calls tools to explore. Every tool result is saved with a query ID.
- It writes a report: is something wrong, in which service, what the cause is, and the
   evidence. Each number in the evidence must name the query ID it came from.
- Every number is checked against the saved result of that query. If one doesn't match, the
   agent gets one chance to fix it; otherwise that claim is removed.

To keep the agent general, its prompt and tool descriptions never mention the app's services or
faults. A unit test checks this.

### Evaluation ([`agent/`](agent/))

**Test set.** I developed the agent on a separate set of development incidents, then froze
it. The final results come from 35 test incidents the agent was never tuned on, recorded in
four separate batches.

**Scoring.** Each run gets three checks:

| Check | Question | Graded by |
|---|---|---|
| Detection | Did it notice the incident (or correctly say nothing is wrong)? | rule |
| Service | Did it blame the right service? | rule |
| Cause | Did it name the right cause? | LLM judge, since the cause is free text |

**Baselines.** To compare against standard monitoring, I built two simple methods and ran
them on the same incidents:

- **Alert rules:** threshold alerts on latency, call rates, errors and CPU, as an on-call
  engineer would set up. The loudest alert is taken as the answer.
- **Correlation ranking:** picks the service whose metrics rise and fall most closely with
  the slowdown.

## 4. Results

### Agent vs. monitoring baselines

**35 test incidents: 26 with a fault, 9 healthy:** The agent uses GPT-6 Luna and runs 3 times per incident; its scores are averaged over the runs. The baselines are deterministic and run once. All numbers are percentages.

| | Right cause | Right service | False alarms |
|---|---|---|---|
| **Agent** | **79%** | **100%** | 7% |
| Alert rules | 38% | 54% | 56% |
| Correlation ranking | 19% | 46% | 0% |

*Right cause and right service: share of the 26 faulty incidents. False alarms: share of the
9 healthy incidents where a problem was reported.*

**Right cause results by fault type:**

| Fault | Incidents | Agent | Alert rules | Correlation |
|---|---|---|---|---|
| Database latency | 2 | 100% | 100% | 0% |
| Cache / database link latency | 4 | 92% | 50% | 50% |
| Cache churn | 4 | 92% | 100% | 25% |
| Duplicate calls | 4 | 100% | 0% | 0% |
| Extra computation *(added after freezing)* | 4 | 92% | 50% | 0% |
| Lock contention | 6 | 50% | 0% | 0% |
| CPU limit | 2 | 33% | 0% | 100% |

### Different LLMs

The same agent and tools on the same 35 incidents. GPT-6 Luna is averaged over 3 runs per
incident, the other models ran once.

| Model | Valid reports | Right cause | False alarms | Median time per run | Cost per run |
|---|---|---|---|---|---|
| GPT-6 Luna *(main result)* | 100% | 79% | 7% | 122 s | $0.03 |
| GPT-6.1 Terra | 100% | 96% | 22% | 76 s | $0.18 |
| DeepSeek V4.1 Flash | 46% | 12% | 44% | 84 s | $0.05 |
| GLM 5.3 Flash | 80% | 0% | 11% | 38 s | $0.02 |
| Qwen3.8 27B | 0% | 0% | – | 7 s | <$0.01 |

*Valid reports: share of runs that produced a complete, parseable report. Cost: tokens used
times the provider's listed price per token (November 2026), averaged per run.*

The model makes the largest difference of anything I changed. GPT-6.1 Terra was more accurate
and faster than my main model, but about six times more expensive per run. Terra is faster because it
runs several tool calls at once and finishes in fewer rounds (7 vs. 10), and it thinks much
less before answering (about 300 vs. 6,000 reasoning tokens per run). The small open models mostly could not complete an
investigation: DeepSeek often returned invalid JSON, GLM's reports failed the evidence check
and were marked "unresolved", and Qwen cited queries that never ran.

The scored outputs behind these tables are in [`results/`](results/), and
[`results/dashboard.html`](results/dashboard.html) shows every run (built by `agent/dashboard.py`).

## 5. Lessons learnt

**Experiments with problems that existing deterministic tools can't solve.** Service crashes and errors already trigger alerts which is much faster and cheaper than using LLM agents. Therefore, LLM agents should only be used for cases where traditional deterministic systems cannot reliably detect the cause.

**The model choice is very important to the agent.** With the same tools and instructions, results ranged from 0% to 96%. The small models could not follow the process; they returned broken reports or cited queries they never ran. A stronger model, on the other hand, was both more accurate and faster.

**Good tools are more important than long instructions.** The biggest improvement came from one tool that shows how each request's path changed during the incident. If I added more instructions into the prompt, it would only help that specific case and could not be generalized for other cases.

**Make the agent show its proof.** AI can sound confident even when it is wrong, so I made the agent back every claim with data, and that data is double-checked automatically.

## 6. Future work

**More realistic tests.** Although the fault incidents that I created can be seen on real production system, because I created all the faults myself, the scale of the application and the faults are not big compared to real production microservices application. Testing on a bigger app, with real incidents would make the results more convincing.

**Harder problems.**  Right now each test has only one fault, it starts suddenly, and the traffic is steady. Real systems are messier, so next I would test several faults at once, problems that build up slowly, and busier, less predictable traffic.

**Fairer comparison.** Compare against existing research tools for finding root causes, test more cases of each fault, and have experts manually check the evaluation results without relying too much on LLM-as-a-judge.

## 7. AI usage

| Step | AI usage |
|---|---|
| Ideation | None. The research idea and questions are my own. |
| System Design | None. I design the system and the agent's flow myself. |
| Implementation | Claude Code helped write and debug code. |
| Evaluation | No AI assistance. The LLM judge that scores the cause is part of the method (see [Evaluation](#evaluation-agent)). |
| Report and documentation | Claude Code helped fix the grammar and wording, it also helps creating graphs in the documentation. |

**Verification.** I reviewed all AI-generated code and verified it with unit tests before using it. Documentation changes made by coding agents are also being carefully proofread.

## Run it yourself

Requires Docker Compose and Python 3.10+.

```sh
docker compose --project-directory hotel-reservation up -d       # start the testbed
python3 -m venv .venv && .venv/bin/python -m pip install -r agent/requirements.txt
cp .env.example .env                                              # add OPENAI_API_KEY

.venv/bin/python -B experiments/run.py run --scenario rate-cache-churn     # record a case
.venv/bin/python -B agent/agent.py experiments/artifacts/<case>            # investigate it
```

Evaluate and view results:

```sh
.venv/bin/python -B agent/evaluate.py run experiments/artifacts/tests/2026* --repeat 3 --output <dir>
.venv/bin/python -B agent/evaluate.py judge <dir>
.venv/bin/python -B agent/dashboard.py <dir> --output results/dashboard.html
```

Live demo (pick a recorded incident, watch the agent investigate, then reveal the answer):

```sh
.venv/bin/python -m pip install -r demo/requirements.txt
.venv/bin/python -m streamlit run demo/app.py
```

The agent queries Prometheus, Loki and Jaeger live, and Jaeger and Loki keep only 7 days of data.
So the agent cannot be re-run on the incidents behind the results above: record new incidents to
reproduce the evaluation, or check the scored outputs in [`results/`](results/).
`demo/prepare_cases.sh` records fresh demo incidents.

Web UIs: app http://localhost:5001 · Grafana http://localhost:3000 · Jaeger
http://localhost:16686 · Prometheus http://localhost:9090

Tests:

```sh
.venv/bin/python -B -m unittest discover -s tests -t .
(cd hotel-reservation && go test ./...)
```

## Repository

| Folder | Contents |
|---|---|
| [`hotel-reservation/`](hotel-reservation/) | The testbed: Go microservices, telemetry, Docker Compose |
| [`experiments/`](experiments/) | Recording incidents: traffic, reversible faults, validation |
| [`agent/`](agent/) | The agent, its tools, evaluation and LLM judge |
| [`demo/`](demo/) | Streamlit app for live demos |
| [`results/`](results/) | Scored evaluation outputs behind the results tables |
| `tests/` | Python tests |

Application code is based on DeathStarBench; see [LICENSE](hotel-reservation/LICENSE).
