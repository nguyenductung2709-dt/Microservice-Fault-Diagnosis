# Hotel Reservation

The application implements a hotel reservation service, build with Go and gRPC, and starting from the open-source project https://github.com/harlow/go-micro-services. The initial project is extended in several ways, including adding back-end in-memory and persistent databases, adding a recommender system for obtaining hotel recommendations, and adding the functionality to place a hotel reservation. 

The supported deployment is Docker Compose. The application provides hotel search, recommendations, authentication, reservations, reviews, and nearby attractions. Services use Go/gRPC, MongoDB, Memcached, Consul, native OpenTelemetry tracing to Jaeger, centralized structured log storage in Loki, and request metrics in Prometheus.

## Requirements

- Docker with Docker Compose v2.
- Go 1.24 or newer for local development and tests. The Docker image includes Go 1.25.1 and vendored dependencies.
- Optional load testing: an external wrk2 executable and LuaSocket.

## Running the application

Build the shared image once, then start the stack:

```bash
docker compose build frontend
docker compose up -d --no-build
```

All ten application services use the same image with different entrypoints. MongoDB data persists in named Docker volumes.

The frontend is available at http://localhost:5001. The host port defaults to 5001 to avoid conflicts with local services on port 5000. To choose another host port, run `HOTEL_HTTP_PORT=5002 docker compose up -d --build`. The frontend continues to listen on port 5000 inside Docker; use the chosen host port for local API requests and workload generation.

Loki stores logs on its `loki-data` Docker volume and its API is available at http://localhost:3100. Prometheus stores metrics on `prometheus-data` and is available at http://localhost:9090. Browse logs, metrics, and traces through Grafana at http://localhost:3000 (default login `admin` / `admin`). Set `GRAFANA_ADMIN_PASSWORD` before startup to choose another password. Grafana Alloy collects stdout/stderr from the ten application containers, eight MongoDB containers, four Memcached containers, and Consul in this Compose project. Loki, Prometheus, and Jaeger are provisioned as Grafana data sources. In Explore, select Loki and use `{job="hotel-reservation", service_name="profile"}` to select profile logs, `{job="hotel-reservation", service_name="mongodb-profile"}` for its database, or `{job="hotel-reservation", service_type="memcached"}` for cache diagnostics. Trace IDs in application log lines link to Jaeger. Trace and span IDs are stored as structured metadata. Loki keeps logs for seven days and Prometheus keeps metrics for fifteen days by default. Grafana, Loki, and Prometheus bind their host ports to loopback.

Log streams have `compose_project`, `service_name`, `service_type` (`application`, `mongodb`, `memcached`, or `consul`), and `container` labels. Alloy scopes collection to the resolved Compose project name, including names selected with `docker compose -p`. MongoDB and Consul retain their native log formats. Memcached runs with `-v` for warnings/errors and may remain quiet during healthy operation; per-command verbosity is not enabled. Infrastructure logs can be matched to application dependency failures by service and time; they do not carry application trace IDs. See [infrastructure log collection](observability/README.md#infrastructure-log-collection) for queries and validation.

The application exposes Prometheus metrics on port 9464 inside each service container; Prometheus scrapes the ten services every ten seconds. OpenTelemetry’s HTTP/gRPC instrumentation exports request-duration histograms. Shared server middleware adds request counts with bounded method/route, result, and status labels.

The same endpoints expose process CPU time and resident memory, Go heap usage, goroutine counts, and GC pause statistics for all ten services. On Linux cgroup v2, they also expose the process's cgroup CPU usage, throttling, memory usage, and memory pressure/OOM counters. Finite CPU and memory limits are exported when configured; the default Compose services have no per-container hard limits, so limit metrics are absent. These collectors use the existing Prometheus scrape targets and require no additional container privileges. Metrics carry `service_name`, `service_version`, and `deployment_environment_name` labels. See [runtime and resource metrics](observability/README.md#runtime-and-resource-metrics) for queries and platform details.

The map uses Leaflet with OpenStreetMap tiles and requires no API key. Your browser needs internet access to load Leaflet and the map tiles. Static frontend files are embedded in the Go executable, so rebuild the image after changing them.

The frontend supports searching by location, dates, and room count; recommendations by distance, rating, or price; hotel details; sign-in; reservations; guest reviews; and nearby restaurants, museums, and cinemas. Choose **Explore stay** on a hotel card or map marker to open its details and booking form. Recommendations do not guarantee availability; reservations check room capacity for the selected stay.

For the bundled sample data, start with April 9–10, 2015. In the sign-in dialog, **Use the demo account** fills in `Cornell_30` / `0000000000`; then select **Sign in**. Credentials are kept in browser memory only and are submitted in POST forms. Reloading the page signs you out. The username reflects the existing seed code's hexadecimal formatting.

Reviews show the content available in the backend. Nearby places show IDs because the attractions RPC returns only IDs. Empty results are expected for hotels or attraction categories without sample data. Booking confirmations create records in the application's MongoDB volume; the frontend does not add payment or cancellation features.

Reservation availability requires enough rooms on every night between check-in and check-out (check-out is excluded). Bookings check MongoDB counts, save the whole stay in one document, and then update Memcached. Existing nightly booking documents remain supported. Missing or unavailable cache entries fall back to MongoDB, and a restarted service uses a fresh cache namespace. Reservation sample data is seeded only when missing, so restarting does not add another sample booking. Existing records are preserved.

The reservation service uses per-hotel locks for the supplied single-replica deployment. Multiple reservation replicas would require database-level coordination before scaling; process-local locks do not coordinate separate replicas.

Run reservation and frontend regression tests with `go test -race -mod=vendor ./services/reservation ./services/frontend`. To exercise real MongoDB and Memcached after building the image, run:

```bash
docker compose run --rm --no-deps --entrypoint go \
  -e RESERVATION_TEST_MONGO_ADDR=mongodb-reservation:27017 \
  -e RESERVATION_TEST_MEMC_ADDR=memcached-reserve:11211 \
  frontend test -mod=vendor ./services/reservation -run TestMongoInventoryIntegration -count=1 -v
```

The integration test creates and removes its own temporary database and uses separate cache keys, preserving application bookings and caches.

The workload itself can be configured using optional enviroment variables. The available configuration items are:

- TLS: Environment variable TLS controls the TLS enablement of gRPC and HTTP communications of the microservices in hotelReservation.
    - TLS=0 or not set(default): No TLS enabled for gRPC and HTTP communication.
    - TLS=1: All the gRPC and HTTP communications will be protected by TLS, e.g. `TLS=1 docker compose up -d`.
    - TLS=<ciphersuite>: Use specified ciphersuite for TLS, e.g. `TLS=TLS_ECDHE_RSA_WITH_AES_128_GCM_SHA256 docker- ompose up -d`. The avaialbe cipher suite can be found at the file [options.go](tls/options.go#L21).

- GC: Environment variable GC controls the garbage collection target percentage of Golang runtime. The default value is 100. See [golang doc](https://pkg.go.dev/runtime/debug#SetGCPercent) for details.

- OTEL_TRACES_SAMPLER / OTEL_TRACES_SAMPLER_ARG: Native OpenTelemetry sampling. Compose defaults to `parentbased_traceidratio` and `1` (100%). Use `OTEL_TRACES_SAMPLER_ARG=0.01 docker compose up -d` for 1%. Incoming parent sampling decisions are preserved. Outside Compose, the default root sampling ratio is 1%.

- OTEL_EXPORTER_OTLP_ENDPOINT: Compose sends OTLP HTTP/protobuf traces to `http://jaeger:4318` (the exporter uses `/v1/traces`). A different compatible OTLP receiver can be supplied. `OTEL_TRACES_EXPORTER=none` disables export.

- APP_VERSION / DEPLOYMENT_ENVIRONMENT: Set the application version and deployment environment consistently on logs and trace resources. Compose defaults to `dev` / `local`. For example, `APP_VERSION=rca-baseline docker compose up -d --build`.

- MEMC_TIMEOUT: Environment variable MEMC_TIMEOUT controls the timeout value in seconds when communicating with memcached. Default is 2 seconds. We may need to increase this value in case of very high work loads.

- LOG_LEVEL: Environment variable LOG_LEVEL controls the log verbosity. Valid values are: ERROR, WARNING, INFO, TRACE, DEBUG. Default value is INFO.

Users may run `docker compose logs <service>` to check the corresponding configurations.

All ten executables use the shared [observability package](observability/README.md) for resource identity, HTTP/gRPC context propagation, dependency spans, error classification, and graceful shutdown. OpenTracing, the Jaeger client SDK, `JAEGER_ENDPOINT`, `JAEGER_SAMPLE_RATIO`, and the old Jaeger address CLI flags have been retired. Compose provides the OTLP endpoint environment variable automatically.

Open http://localhost:16686 to view traces. Make a request in the frontend, refresh Jaeger, select **frontend** under **Service**, and choose **Find Traces**. A hotel search spans frontend, search, geo, rate, reservation, and profile. Other services appear after requests that use them. Jaeger stores traces in Badger on the named `jaeger-data` Docker volume, with disk-synced writes and seven-day retention. Traces survive Jaeger restarts and container recreation. Set `JAEGER_TRACE_RETENTION` to a Go duration such as `336h` to change retention. Removing the volume (including `docker compose down -v`) removes the stored traces. This uses Jaeger's [documented local storage backend](https://www.jaegertracing.io/docs/1.76/deployment/#badger---local-storage).

Application services and Jaeger have a 30-second Docker stop grace period so their bounded drains and telemetry/storage shutdowns can finish. Reservation database startup uses a ten-second context and emits a correlated dependency span. Connection or seed failures return through the shared runtime, which flushes finished spans before the process exits. Shutdown flushing requires a reachable trace backend; abrupt application termination such as SIGKILL can still discard spans in the application's memory buffer.

## Workload generation

For repeatable RCA cases with baseline/incident/recovery windows, telemetry
exports, and recovery journals, see the [five experiment scenarios](experiments/README.md).

```bash
../wrk2/wrk -D exp -t <num-threads> -c <num-conns> -d <duration> -L -s ./wrk2/scripts/hotel-reservation/mixed-workload_type_1.lua http://localhost:5001 -R <reqs-per-sec>
```

## Repository layout

- `cmd/`: service executables and the sample database seeds used at startup.
- `services/`: service implementations, protobuf APIs, embedded frontend, and tests.
- `observability/`: shared logging/tracing runtime and documentation.
- `dialer/`, `registry/`, `tls/`, `tune/`: shared transport and runtime configuration.
- `vendor/`: pinned dependencies for offline Go builds and tests.
- `.bingo/`: pinned tools used to regenerate protobuf code with `make proto`.
- `wrk2/scripts/hotel-reservation/`: hotel workload for RCA experiments.

The unused legacy JSON asset package, generic wrk examples, and alternative deployment manifests have been removed. Active sample data lives in `cmd/*/db.go`.

## Development

```bash
make help
go test -race -mod=vendor ./...
```

GitHub Actions runs application and database-backed integration tests with the race detector, observability tests for tracing/logging/metrics, golangci-lint (blocking on new findings), `go vet`, service binary builds, Compose configuration validation, and a Docker image build on pushes and pull requests. The workflow runs checks only; it does not publish or deploy images.

The shared [observability documentation](observability/README.md) describes the logging contract and optional real-storage integration checks. The application derives from [DeathStarBench](https://github.com/delimitrou/DeathStarBench) and [go-micro-services](https://github.com/harlow/go-micro-services); retain the bundled license when redistributing it.
