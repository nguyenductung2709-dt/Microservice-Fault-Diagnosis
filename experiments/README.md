# RCA experiments

One healthy control and four reversible faults. Each run sends hotel-search and
restaurant requests through the running app, then saves real metrics, logs, and
traces for an RCA agent to investigate. It does not create bookings.

## Run

Start the app using the [project guide](../hotel-reservation/README.md). You need Python 3.10+ on
macOS/Linux and Docker Compose v2. From the repository root:

```sh
python3 experiments/run.py run --scenario rate-service-stall
python3 experiments/run.py run --all --repeat 3
```

Default: 20-second warm-up, then 120 seconds each for baseline, incident, and
recovery, at two requests/second. Add `--quick` for a smoke check with 20-second
phases; use the defaults for agent evaluation. See
`python3 experiments/run.py run --help` for options.
For another Compose project, put `--project NAME` before `run`.

| `--scenario` | Injected change | Look for |
| --- | --- | --- |
| [`healthy`](scenarios/01-healthy.md) | None | Successful requests, available services |
| [`profile-cache-outage`](scenarios/02-profile-cache-outage.md) | Stop `memcached-profile` | Cache errors, MongoDB fallback, possible hotel-search timeouts |
| [`rate-service-stall`](scenarios/03-rate-service-stall.md) | Pause `rate` | Failed rate scrapes, hotel-search timeouts; restaurants stay healthy |
| [`attractions-db-outage`](scenarios/04-attractions-db-outage.md) | Stop `mongodb-attractions` | Restaurant failures and database errors; app scrapes and hotel searches stay healthy |
| [`frontend-cpu-contention`](scenarios/05-frontend-cpu-contention.md) | Limit frontend to 0.25 CPU cores + busy worker | Increasing cgroup throttling, possible latency increase |

Each scenario guide explains the expected signals and interpretation limits.

The workload uses the sample stay and demo login from the project guide.
Override `RCA_USERNAME` and `RCA_PASSWORD` if your credentials differ.

## Evaluate the agent

Each run creates an ignored folder under `experiments/artifacts/`:

```text
<run>/
  agent_input/
    prompt.md           # Symptoms and approximate time
    metrics.json        # Prometheus evidence
    logs.json           # Loki evidence
    traces.json         # Jaeger evidence
  control/
    ground_truth.json   # Known cause, expected diagnosis, timing, validation
    recovery.json       # Saved state for restoring the system
```

First check `ground_truth.json` → `validation.passed`. Give the agent access only
to `agent_input/`, keeping the repository and control files outside its access.
Then compare its diagnosis with `expected_diagnosis` and check its evidence
citations. Judge the cause, causal explanation, and uncertainty; exact wording
isn't required. Evaluation is manual.

For example, rate unavailability does not prove Docker paused it. CPU pressure
can still return HTTP 200, and the healthy case should allow “no supported incident.”
Trace exports cover the runner's requests; logs may include background activity.
Request results stay in memory for validation and prompt generation.

## Run the agent

See the [agent guide](../agent/README.md) for a one-case Ollama quickstart, saved cases,
options, results, and troubleshooting. Investigating a saved bundle needs Python
3.10+ and Ollama, without a running Docker stack or pip dependencies.

The [agent internals](../agent/design.md) describe retrieval, context limits, and
report checks. Agent output still requires comparison with the separate ground
truth as described above.

## Recover an interrupted run

Ctrl+C attempts cleanup. After a killed runner or failed cleanup, run:

```sh
python3 experiments/run.py recover experiments/artifacts/<run>
```

This starts stopped targets, unpauses rate, or removes the CPU quota and worker.
The CPU worker also expires automatically. Run one experiment per Compose
project at a time; CPU experiments require an initially unlimited quota.

## Offline tests

```sh
python3 -B -m unittest discover -s experiments -p 'test_*.py' -v
```
