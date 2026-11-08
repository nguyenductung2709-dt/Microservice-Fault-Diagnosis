# Hotel Reservation RCA

A Go microservice app for developing a root cause analysis agent. It includes
hotel search, bookings, reviews, and nearby places, plus telemetry and repeatable
failure experiments.

## Try the local agent

To investigate saved evidence with Ollama and Qwen 3 14B, follow the
[agent guide](../agent/README.md). This needs Python 3.10+ and Ollama; Docker
is needed only to collect new experiments. The [repository quickstart](../README.md)
includes a command for an existing case on this machine.

## Start the application

You need Docker with Compose v2. From the repository root:

```sh
cd hotel-reservation
docker compose build frontend
docker compose up -d --no-build
```

The shared image contains all ten services. Rebuild it after changing Go code
or the embedded frontend.

| Open | Address |
| --- | --- |
| App | http://localhost:5001 |
| Grafana | http://localhost:3000 — login `admin` / `admin` |
| Jaeger traces | http://localhost:16686 |
| Prometheus metrics | http://localhost:9090 |
| Loki API | http://localhost:3100 |

Try **April 9–10, 2015** with the sample data. The demo login is `Cornell_30` /
`0000000000`. Bookings persist in MongoDB. The map needs internet access.

Set `HOTEL_HTTP_PORT` to change the app port and `GRAFANA_ADMIN_PASSWORD` to
change Grafana's initial password. Stop the stack with `docker compose down`.
Adding `-v` deletes its stored databases and telemetry.

## Investigate a problem

- **Traces:** services send OpenTelemetry traces directly to Jaeger.
- **Logs:** Alloy collects application, MongoDB, Memcached, and Consul logs into Loki.
- **Metrics:** Prometheus scrapes all ten services every ten seconds, including
  request, Go runtime, process, and Linux cgroup measurements.

In Grafana Explore, select Loki and start with:

```logql
{job="hotel-reservation", service_name="profile"}
{job="hotel-reservation", service_name="mongodb-profile"}
```

Application logs link to traces through `trace_id`; infrastructure logs can be
matched by service and time. For CPU throttling, select Prometheus and query
`rate(cgroup_cpu_throttled_seconds_total{service_name="frontend"}[2m])`.
CPU and memory limit metrics appear only when finite limits are configured.

Compose samples all traces by default. Jaeger and Loki retain seven days;
Prometheus retains fifteen. Data survives container recreation in named volumes.
See [Compose settings](docker-compose.yml) for ports, sampling, and retention,
and [observability code](observability/) for instrumentation details.

## Run an experiment

With the stack running, from the repository root:

```sh
python3 experiments/run.py run --scenario rate-service-stall
```

The runner applies a known fault, restores the system, and saves evidence for
agent evaluation. See the [experiment guide](../experiments/README.md) for the five
scenarios, output files, and evaluation steps. Requires Python 3.10+.

## Develop

Local Go development uses Go 1.25.1; dependencies are vendored.

```sh
go test -race -mod=vendor ./...
make proto  # Regenerate protobuf code with the pinned tools in .bingo/
```

The [repository guide](../README.md) lists the separate agent and experiment
checks. CI also runs database-backed integration tests and lint checks. Service code is
in `services/`, startup and sample data in `cmd/`, and shared telemetry in
`observability/`. Reservation locking supports the single-replica Compose setup;
scaling it requires database-level coordination.

Based on [DeathStarBench](https://github.com/delimitrou/DeathStarBench) and
[go-micro-services](https://github.com/harlow/go-micro-services). See [LICENSE](LICENSE).
