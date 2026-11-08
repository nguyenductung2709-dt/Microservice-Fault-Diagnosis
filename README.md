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
incident prompt in `agent_input/`, plus private ground truth, validation results,
and a recovery journal in `control/`. A successful injection alone is insufficient:
validation checks actual latency, the expected evidence pattern, availability,
request success, and recovery. After an interrupted run:

```sh
python3 -B experiments/run.py recover experiments/artifacts/<run>
```

App: http://localhost:5001 · Grafana: http://localhost:3000 (`admin` / `admin`)
· Jaeger: http://localhost:16686 · Prometheus: http://localhost:9090

## Investigate saved evidence

Uses the OpenAI Agents SDK and an OpenAI API key. Install the pinned SDK in a
local virtual environment:

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r agent/requirements.txt
cp .env.example .env  # On a fresh checkout; put your API key in .env.
.venv/bin/python -B agent/agent.py experiments/artifacts/examples/cache-churn --dry-run
.venv/bin/python -B agent/agent.py experiments/artifacts/examples/cache-churn
```

Local examples also include `examples/healthy` and `examples/database-latency`.
Generated artifacts are ignored by Git; collect cases first on a fresh checkout.
The agent loads the repository's `.env` automatically. Existing shell variables
take precedence. `.env` is ignored by Git; `.env.example` contains no credentials.

The agent has three read-only tools: search original records, follow a trace,
and summarize a chosen time window. It chooses the investigation order and
writes a Markdown diagnosis. Results, the complete conversation, inspected
indices, token usage, and input hashes are saved under `<case>/diagnoses/`.
The default model is `gpt-5.4-mini`; override it with `--model` or
`OPENAI_DEFAULT_MODEL`. Use `--reasoning-effort auto` for models that do not accept
a reasoning setting. `--max-turns` limits SDK model turns; exceeding it saves the
audit without publishing a diagnosis. `--max-output-tokens` defaults to 8192 per
call, including reasoning, and `--verbose` prints tool queries and results.

The SDK runs the tool loop through the Responses API and exports traces by
default. The incident prompt, inventory, and selected tool results are sent to
OpenAI. Use `--no-tracing` to disable SDK trace export while keeping the local
transcript, timing, token usage, and inspected-record audit. Dry runs require no
API key and make no API calls.

Only prompt and telemetry files are loaded; the model cannot read control files
or execute shell commands. Citation checks establish that referenced records were
inspected, not that the causal explanation is correct. Agent accuracy still needs
to be evaluated against the private ground truth.

## Code and checks

- `hotel-reservation/`: Go application, observability, and Docker configuration.
- `experiments/`: workload, reversible faults, validation, and compressed export.
- `agent/`: one Agents SDK agent, evidence access, and window summaries.

```sh
.venv/bin/python -B -m unittest discover -s agent -p 'test_*.py'
.venv/bin/python -B -m unittest discover -s experiments -p 'test_*.py'
```

Go dependencies are vendored for reproducible builds. Application code is based
on DeathStarBench; see [LICENSE](hotel-reservation/LICENSE).
