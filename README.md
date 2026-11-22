# Hotel Reservation RCA

An LLM agent that finds the root cause of slowdowns in a microservice app. Given only a
symptom ("requests to `/hotels` appeared slower") and a time window, it investigates
metrics, logs and traces on its own and reports a cause backed by cited evidence.

The project compares the agent with standard monitoring methods on recorded incidents,
focusing on faults that dashboards and alerts cannot name.

## Result

On 35 recorded incidents (26 faults, 9 healthy controls), with GPT-6 Luna (3 runs per case, averaged):

| | Right cause | Right service | False alarms |
|---|---|---|---|
| **Agent** | **79%** | **100%** | 0.7 of 9 |
| Alert rules | 38% | 54% | 5 of 9 |
| Correlation ranking | 19% | 46% | 0 of 9 |

Both monitoring methods score zero on duplicate calls and lock contention, where the agent
finds the cause. On a fault family invented after the agent was frozen, it was right on
3.7 of 4 cases on average. The same agent reaches 96% with GPT-6.1 Terra and 0–12% with small open models.

## Repository

| Folder | Contents |
|---|---|
| [`hotel-reservation/`](hotel-reservation/) | The testbed: Go microservices, telemetry, Docker Compose |
| [`experiments/`](experiments/) | Recording incidents: traffic, reversible faults, validation |
| [`agent/`](agent/) | The agent, its tools, evaluation and LLM judge |
| [`demo/`](demo/) | Streamlit app for live demos |
| `tests/` | Python tests |

## Quick start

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

Jaeger and Loki keep 7 days of data; `demo/prepare_cases.sh` records fresh demo incidents.

Web UIs: app http://localhost:5001 · Grafana http://localhost:3000 · Jaeger
http://localhost:16686 · Prometheus http://localhost:9090

## Tests

```sh
.venv/bin/python -B -m unittest discover -s tests -t .
(cd hotel-reservation && go test ./...)
```

Application code is based on DeathStarBench; see [LICENSE](hotel-reservation/LICENSE).
