# RCA scenarios

Five repeatable cases for developing an RCA agent: one healthy control and four
faults. Each uses the same read-only hotel-search/restaurant workload and records
warm-up, baseline, incident, and recovery windows. No booking endpoint is called.

| Scenario | Change | Main evidence |
| --- | --- | --- |
| [Healthy](scenarios/01-healthy.md) | No fault | Successful requests and stable service availability |
| [Profile cache outage](scenarios/02-profile-cache-outage.md) | Stop `memcached-profile` | Cache errors, MongoDB fallback, possible client timeouts |
| [Rate service stall](scenarios/03-rate-service-stall.md) | Pause `rate` | Hotel-search failures/timeouts and failed rate scrapes |
| [Attractions DB outage](scenarios/04-attractions-db-outage.md) | Stop `mongodb-attractions` | Restaurant failures and MongoDB dependency errors |
| [Frontend CPU contention](scenarios/05-frontend-cpu-contention.md) | Temporary quota and bounded CPU worker | Frontend cgroup throttling and possible latency growth |

## Run

Requires Python 3.10+ on macOS/Linux, Docker Compose v2, and the running local
single-replica stack with the current observability image. Start it using the
project README. The runner uses only Python's standard library and the Docker CLI.

From `hotel-reservation/`:

```sh
python3 experiments/run.py list
python3 experiments/run.py run --all --quick
python3 experiments/run.py run --scenario profile-cache-outage
python3 experiments/run.py run --all --repeat 3
```

Default: 20-second warm-up, then **120 seconds per window**, two requests/second,
three-second client timeout, and a ten-second export settling period. `--quick`
uses ten-second warm-up and 20-second windows for smoke validation. Prefer the
default windows for agent experiments; Prometheus samples every ten seconds.
`--phase-seconds`, `--warmup-seconds`, `--rps`, and `--output` are configurable.
Use `--project NAME` before `run` for another existing Compose project; published
API ports are discovered from its Compose configuration.

Hotel search uses the seeded April 9–10, 2015 stay and San Francisco coordinates.
Restaurant reads use hotel 1 and the demo account. Override `RCA_USERNAME` and
`RCA_PASSWORD` if needed; request observations exclude credentials.

## Case files

Each run creates an opaque, time-stamped directory under `experiments/artifacts/`:

```text
<case>/agent_input/
  prompt.md           # observed symptoms and an approximate report time
  metrics.json        # Prometheus measurements
  logs.json           # Loki application and infrastructure logs
  traces.json         # Jaeger request traces; missing IDs reported
<case>/control/
  ground_truth.json   # known fault, expected diagnosis, timing, settings, checks
  recovery.json       # saved state and idempotent recovery journal
```

Give the agent access only to `agent_input/` as a standalone directory. Keep the
case parent, repository, `control/`, scenario runbooks, and repeatability reports
outside its access. An agent with shell access to the whole repository could
still read the answers; a directory name alone does not restrict access.

The prompt reports observed request failures or increased latency around an
approximate UTC minute. Otherwise it asks neutrally whether anything is abnormal.
It does not name the fault or label phase boundaries. Evidence spans before and
after the report time; the agent infers service dependencies from traces.

The runner keeps request results in memory for validation, prompt generation,
and selecting workload trace IDs. It exports metrics, logs, and those traces
from baseline through recovery, directly into `agent_input/`. Live trace
discovery is a later agent capability. Logs may include other/background traffic.
Loki pagination reports ambiguous boundaries instead of silently truncating data.
Generated artifacts are Git-ignored.

`ground_truth.json` contains the actual scenario and target, detailed phase
and injection-completion times, observation bounds, workload settings, execution
errors, and `validation`. Checks cover healthy baseline/recovery, scrape and
trace coverage, telemetry presence, the expected fault signals, and cleanup.
A passing run is usable for evaluation; it does not mean an agent solved it.
A failed or interrupted run records its state here and may have partial evidence.
A short result is printed in the terminal.

For manual evaluation, compare the agent's diagnosis with `expected_diagnosis`
in this hidden file: its conclusion, evidence to check, and limitations. Check
its citations against the exported evidence. Treat these as a rubric rather than
requiring identical wording or every possible signal. For example, rate-service
unavailability does not establish that Docker paused it. Cache fallback can
succeed, and CPU throttling need not cause HTTP errors. The healthy case should
allow a conclusion of no supported incident in the observed workload.

Evaluation is manual for this MVP.

## Recovery

Only one runner per Compose project can hold the experiment lock. Ordinary
errors, Ctrl+C, and SIGTERM attempt cleanup before exporting partial data. The
saved journal also supports recovery after a killed runner:

```sh
python3 experiments/run.py recover experiments/artifacts/<case>
```

Recovery starts stopped targets, unpauses rate, removes the temporary CPU quota,
and stops its owned CPU worker. The worker also expires after its configured
fault duration plus 60 seconds. SIGKILL cannot run cleanup, so use `recover`
before another case. CPU experiments refuse existing finite CPU limits. An
original zero/default quota is restored as Docker's explicit unlimited `-1`.
No containers or database volumes are deleted. Avoid changing the selected
containers manually while a case is running.

## Checks

```sh
python3 -m unittest discover -s experiments -p 'test_*.py' -v
```

Tests cover partial-injection cleanup, recovery from the disk journal, CPU quota
restoration, preservation of custom limits, log pagination, credential exclusion,
private input separation, prompt behavior, the six-file run output, and export
failure reporting. Docker's [pause](https://docs.docker.com/reference/cli/docker/container/pause/),
[stop](https://docs.docker.com/reference/cli/docker/container/stop/), and
[update](https://docs.docker.com/reference/cli/docker/container/update/) commands
provide the fault controls.
