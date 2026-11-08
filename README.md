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

Requires a running Ollama server and a downloaded model. No Python packages or
API key are needed.

```sh
ollama pull qwen3:14b
python3 -B agent/agent.py experiments/artifacts/examples/cache-churn --dry-run
python3 -B agent/agent.py experiments/artifacts/examples/cache-churn
```

Local examples also include `examples/healthy` and `examples/database-latency`.
Generated artifacts are ignored by Git; collect cases first on a fresh checkout.

The agent has three read-only tools: search original records, follow a trace,
and summarize a chosen time window. It chooses the investigation order and
writes a Markdown diagnosis. Results, the complete conversation, inspected
indices, token usage, and input hashes are saved under `<case>/diagnoses/`.
Use `--model`, `--max-turns`, `--context`, or `--verbose` as needed.

Only prompt and telemetry files are loaded; the model cannot read control files
or execute shell commands. Citation checks establish that referenced records were
inspected, not that the causal explanation is correct. Agent accuracy still needs
to be evaluated against the private ground truth.

## Code and checks

- `hotel-reservation/`: Go application, observability, and Docker configuration.
- `experiments/`: workload, reversible faults, validation, and compressed export.
- `agent/`: Ollama loop, evidence access, and window summaries.

```sh
python3 -B -m unittest discover -s agent -p 'test_*.py'
python3 -B -m unittest discover -s experiments -p 'test_*.py'
```

Go dependencies are vendored for reproducible builds. Application code is based
on DeathStarBench; see [LICENSE](hotel-reservation/LICENSE).
