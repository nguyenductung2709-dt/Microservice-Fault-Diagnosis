# Shared observability

Every service executable starts through `observability.Run`. The package initializes native OpenTelemetry tracing, installs W3C Trace Context and Baggage propagation, provides the same service identity to the JSON logger, and flushes queued spans after graceful HTTP/gRPC shutdown. Jaeger remains the trace backend; an OpenTelemetry Collector is not required for this milestone.

## Identity contract

| Resource field | Default / configuration |
| --- | --- |
| `service.name` | Executable's service name; optional `OTEL_SERVICE_NAME` override |
| `service.namespace` | `hotel-reservation` |
| `service.version` | `SERVICE_VERSION`, otherwise the build-time `Version` value (`dev`) |
| `service.instance.id` | Fresh UUID for each process |
| `deployment.environment.name` | `DEPLOYMENT_ENVIRONMENT`, otherwise `local` |
| `host.name` | Operating-system hostname (container hostname in Compose) |

`OTEL_RESOURCE_ATTRIBUTES` can override deployment metadata such as namespace, instance ID, and version. `OTEL_SERVICE_NAME` has priority for the service name. Timestamps use UTC. Use a version identifying the tested build for RCA experiments; Compose passes `APP_VERSION` into both the Docker build and service environment.

## Transport and sampling

- Application gRPC clients use a five-minute keepalive interval, matching the servers' default minimum, with a 120-second acknowledgement timeout. Idle connections do not send keepalive pings. This avoids `too_many_pings` disconnects caused by an unset client interval being clamped to ten seconds.
- Traces use OTLP **HTTP/protobuf**. Standard `OTEL_EXPORTER_OTLP_ENDPOINT`, `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT`, and exporter header settings are supported. Trace-specific settings take priority over common settings.
- Compose sets `OTEL_EXPORTER_OTLP_ENDPOINT=http://jaeger:4318`. Outside Compose, the exporter defaults to `http://localhost:4318/v1/traces`.
- `OTEL_TRACES_SAMPLER=parentbased_traceidratio` preserves incoming parent sampling decisions. `OTEL_TRACES_SAMPLER_ARG` defaults to `1` in Compose and `0.01` outside it. Ratios outside `[0, 1]` and non-finite values are rejected.
- Supported sampler names: `always_on`, `always_off`, `parentbased_always_on`, `parentbased_always_off`, `traceidratio`, `parentbased_traceidratio`.
- `OTEL_TRACES_EXPORTER=none` or `OTEL_SDK_DISABLED=true` disables recording/export. Invalid configuration fails startup with an explanatory error.
- Exports run asynchronously with bounded buffering. Receiver outages do not block application requests. Export errors are logged; buffered traces may be dropped during outages.
- SIGINT/SIGTERM starts a bounded server drain, followed by a separate bounded exporter shutdown. Export failures do not change successful application responses.

The old OpenTracing/Jaeger SDKs and their environment variables have been removed. OTLP HTTP is supported by the pinned Jaeger 1.76.0 image on its internal port 4318. Compose uses persistent Badger storage on `jaeger-data`, with `BADGER_CONSISTENCY=true` to sync writes to disk. The volume mounts at `/tmp` so Jaeger's existing non-root user can create `/tmp/jaeger/keys` and `/tmp/jaeger/values` without an ownership initialization container. Traces survive Jaeger restarts and container recreation. Retention defaults to seven days (`JAEGER_TRACE_RETENTION=168h`); changing that setting requires recreating Jaeger. Removing the volume removes its traces. See the [Jaeger Badger storage documentation](https://www.jaegertracing.io/docs/1.76/deployment/#badger---local-storage).

Compose gives each application service and Jaeger a 30-second stop grace period, allowing bounded request drains, dependency cleanup, and telemetry/storage shutdowns to complete before Docker forces termination. Reservation initialization now passes a ten-second context through MongoDB connection and idempotent seed operations. Its `mongodb_reservation_seed` dependency span covers initialization, and failure events identify the connect, reservation seed, or capacity seed phase. Initialization failures return through `observability.Run`, allowing finished spans to be exported before `main` exits with code 1. The separate database disconnect context is bounded to three seconds. Startup failure and flush behavior are tested in actual subprocesses with an OTLP HTTP receiver; run `go test -race -mod=vendor ./cmd/reservation ./observability`.

Persistence applies to spans accepted by Jaeger. Exporter outages can still exhaust application buffers, and abrupt application SIGKILL cannot run deferred flushing. Existing Loki and Prometheus volumes continue to retain logs and metrics independently.

## Instrumentation contract

- `HTTPHandler` creates route-based server spans, extracts W3C parent context, and preserves the original application request. Query strings, credentials, bodies, and response payloads are not captured by the middleware. Application code can add selected safe attributes explicitly.
- `GRPCServerOption` and `GRPCClientOption` install the official OpenTelemetry stats handlers and consistent `error.type` classification. RPC messages are not captured.
- `StartDependency` creates a client span with `db.system.name`, `server.address`, and `dependency.name`. Pass the returned context to the dependency call, call `RecordError` with its result, then end the span.
- `ErrorType` classifies errors as `timeout`, `canceled`, `unavailable`, `invalid_argument`, `unauthenticated`, `permission_denied`, `not_found`, `conflict`, `resource_exhausted`, or `internal`. A Memcached miss is `cache_miss`; `RecordError` treats expected cache misses and absent MongoDB documents as normal dependency outcomes.
- `Logger(ctx)` returns a logger enriched with the current `trace_id` and `span_id`. Service-specific events are implemented across all ten services. Compose runs Grafana Alloy to collect stdout/stderr from application and infrastructure containers and sends logs to Loki.

All ten services have native HTTP/gRPC instrumentation. Existing MongoDB/Memcached spans use the shared dependency helper. Database reads in the hotel-search path propagate their dependency context, including concurrent profile/rate lookups. Each service exports HTTP and gRPC duration histograms from the OpenTelemetry instrumentation, plus request counters from shared middleware, on internal port 9464. Counter labels are bounded to method/route, status, and outcome; request IDs and business identifiers are not metric labels. Prometheus scrapes all ten services every ten seconds and persists metrics in `prometheus-data` for fifteen days. Alloy collects logs from the ten application containers and thirteen infrastructure containers in the same Compose project and adds low-cardinality project/service/type/container labels. Trace/span IDs remain structured metadata rather than labels. Loki persists data on the `loki-data` volume with seven-day retention; its unauthenticated API is published only on host loopback for local development. Grafana is available on host port 3000 with Loki, Prometheus, and Jaeger provisioned as data sources. Log trace IDs link to the matching Jaeger trace.

## Runtime and resource metrics

Each service's existing metrics endpoint also registers the standard
[Prometheus Go and process collectors](https://pkg.go.dev/github.com/prometheus/client_golang/prometheus/collectors).
Their samples carry the same `service_name`, `service_version`, and
`deployment_environment_name` labels as request metrics. Each runtime has its
own registry, so multiple service runtimes do not share or overwrite identities.
Collector labels exclude host names, cgroup paths, process IDs, and business
identifiers. Prometheus adds its usual `job` and `instance` target labels and
continues to scrape the same ten endpoints every ten seconds.

| Measurement | Metrics |
| --- | --- |
| Process CPU time | `process_cpu_seconds_total` |
| Resident memory | `process_resident_memory_bytes` |
| Go heap allocation | `go_memstats_heap_alloc_bytes`, `go_memstats_alloc_bytes_total` |
| Goroutines and OS threads | `go_goroutines`, `go_threads` |
| GC pause time and cycle count | `go_gc_duration_seconds_sum`, `go_gc_duration_seconds_count` |
| Process start and file descriptors | `process_start_time_seconds`, `process_open_fds`, `process_max_fds` |
| Cgroup CPU time and throttling | `cgroup_cpu_usage_seconds_total`, `cgroup_cpu_throttled_seconds_total`, `cgroup_cpu_periods_total`, `cgroup_cpu_throttled_periods_total` |
| Cgroup memory usage | `cgroup_memory_usage_bytes` |
| Configured cgroup limits | `cgroup_cpu_limit_cores`, `cgroup_memory_limit_bytes` |
| Memory pressure and OOM | `cgroup_memory_events_total`, with bounded `event` values: `low`, `high`, `max`, `oom`, `oom_kill`, `oom_group_kill` |

Process metrics depend on platform support; the deployed Linux containers
provide CPU, resident memory, and file descriptor statistics. Go runtime metrics
also work during local development. GC pause statistics describe stop-the-world
pauses, rather than total GC CPU time.

The cgroup collector reads `/proc/self/cgroup` to resolve the process's cgroup
under `/sys/fs/cgroup`. It supports cgroup v2, including nested memberships and
container cgroup namespaces. It uses existing read-only kernel files and adds
no Docker socket access, host mounts, or privileged containers. Cgroup CPU and
memory usage include other processes in the same cgroup and descendant groups;
memory usage also includes file cache, unlike process RSS or Go heap allocation.
The throttling counters describe this cgroup's own CPU bandwidth enforcement.
Configured limits are the current cgroup's limits; ancestors can impose further
constraints. See the [kernel cgroup v2 reference](https://docs.kernel.org/admin-guide/cgroup-v2.html).

Unlimited CPU quotas and memory limits omit the corresponding limit samples.
The default Compose stack does not set per-container CPU or memory limits, so
those two families are normally absent. Missing, inaccessible, malformed, or
cgroup v1 files omit affected samples without breaking request/runtime metrics
or the HTTP scrape. Counters reset when a process or cgroup is replaced; only
values successfully scraped before a crash remain in Prometheus history. An OOM
kill between scrapes can terminate the exporter before its updated counter is
collected.

Example queries in Prometheus or Grafana Explore:

```promql
# CPU cores consumed (1 means one fully utilized core)
rate(process_cpu_seconds_total{service_name="frontend"}[2m])

# Process resident memory, Go heap, and goroutines
process_resident_memory_bytes{service_name="frontend"}
go_memstats_heap_alloc_bytes{service_name="frontend"}
go_goroutines{service_name="frontend"}

# Average GC pause in seconds; no cycles in the window produces NaN
rate(go_gc_duration_seconds_sum[5m]) / rate(go_gc_duration_seconds_count[5m])

# Fraction of CPU enforcement periods throttled
rate(cgroup_cpu_throttled_periods_total[5m]) / clamp_min(rate(cgroup_cpu_periods_total[5m]), 1e-9)

# Cgroup memory as a percentage of a configured finite limit
100 * cgroup_memory_usage_bytes / cgroup_memory_limit_bytes

# Observed OOM kills
increase(cgroup_memory_events_total{event="oom_kill"}[10m])
```

Runtime tests scrape independent registries and verify service identity and
live Go/GC measurements. Cgroup fixtures cover root/nested membership, kernel
unit conversions, finite/unlimited limits, bounded event labels, changing
values, and missing/malformed/unsupported files. Run
`go test -race -mod=vendor ./observability ./cmd/reservation`.

## Infrastructure log collection

Alloy discovers containers every ten seconds and keeps only this Compose
project's ten application services, eight `mongodb-*` services, four
`memcached-*` services, and `consul`. Compose supplies its resolved project name
through `COMPOSE_PROJECT_NAME`, so `docker compose -p another-name` scopes the
collector to that project. Other projects and the observability containers
are excluded from this pipeline.

The common stream labels are `job="hotel-reservation"`, `compose_project`,
`service_name`, `service_type`, and `container`. `service_type` is one of
`application`, `mongodb`, `memcached`, or `consul`. Database/cache identifiers,
request values, trace IDs, and connection IDs are not index labels.

MongoDB JSON and Consul text lines are retained in their native formats.
Memcached uses `-v` to emit errors and warnings; higher verbosity would include
client commands/responses and is not enabled. Healthy Memcached containers can
produce no log lines. See the [Memcached configuration guide](https://docs.memcached.org/serverguide/configuring/).
Only application streams run through the trace/span metadata extraction stage.
Infrastructure logs retain Docker timestamps and use the same seven-day Loki
retention. They can be related to application dependency spans by service and
time; they do not acquire application trace IDs.

In Grafana Explore with Loki selected, use:

```logql
{job="hotel-reservation", service_name="mongodb-reservation"}
{job="hotel-reservation", service_type="mongodb"} | json | s=~"W|E|F"
{job="hotel-reservation", service_type="memcached"}
{job="hotel-reservation", service_type="consul"} |= "[ERROR]"
```

Add `compose_project="your-project-name"` when selecting a particular project.
Existing application selectors using only `job` and `service_name` continue to
work for historical logs. The `service_type` and `compose_project` labels are
present on logs ingested after this collector change.

Validate and apply collector changes without restarting databases:

```sh
docker compose config --quiet
docker compose run --rm --no-deps alloy validate /etc/alloy/config.alloy
docker compose up -d --no-deps alloy
```

Changing Memcached command arguments requires recreating the affected cache
containers; their caches are repopulated by normal application reads. Cache
clients resolve server addresses at application startup, so restart the affected
application services after recreating caches to refresh their addresses and
connections:

```sh
docker compose up -d --no-deps alloy memcached-rate memcached-review memcached-profile memcached-reserve
docker compose restart rate review profile reservation
```

Application restarts run their existing database initialization routines.

## Structured log contract

`NewLogger` writes one JSON object per line to stdout in the service runtime. Each event includes `timestamp` (UTC RFC3339 with fractional seconds), `level`, `message`, and the six identity fields above (`host.name` included). Writes through a shared logger are synchronized. Existing zerolog calls inherit JSON formatting once `Run` initializes the runtime; service-specific event contracts are described below. Third-party output, `fmt.Print`, standard-library logging, and package initialization before `Run` are outside this contract.

Use `logger := observability.Logger(ctx)` followed by `logger.Info().Str("event", "booking.created").Msg("Booking created")`. The helper honors a zerolog logger attached to the context, otherwise it uses the process logger. Pass the current operation's context: a dependency context produces the dependency span ID. Valid unsampled spans still supply correlation IDs, although their traces may not be stored. Background events without a span omit both IDs. The helper does not automatically redact arbitrary application messages; callers must choose safe fields.

Shared HTTP and gRPC server middleware emit one completion event per request/RPC (subject to the existing `LOG_LEVEL` filter):

| Field | HTTP | gRPC server |
| --- | --- | --- |
| `event` | `http.request.completed` | `rpc.server.completed` |
| `operation` | Method plus configured route | Full RPC method |
| Protocol fields | `http.request.method`, `http.route`, `http.response.status_code` | `rpc.system`, `rpc.service`, `rpc.method`, `rpc.grpc.status_code` (numeric) |
| Shared result fields | `duration_ms`, `outcome`, `error.type` on failures | Same |
| Correlation | HTTP server span IDs | RPC server span IDs |

HTTP success is `info`/`success`; 4xx is `warn`/`rejected`; 5xx is `error`/`error`. An aborted/panicking handler emits `error`/`error` with `handler.aborted=true` and no invented response status; panic handling remains with the HTTP server. gRPC success is `info`/`success`, cancellation is `info`/`canceled`, expected request/authentication/conflict errors are `warn`/`rejected`, and other failures (including deadline, unavailable and resource exhausted) are `error`/`error`. Both unary and streaming RPCs log at completion. Outbound gRPC calls remain traced without generating a second completion log on the client.

These completion events use an allowlist: configured routes/methods and classified results only. They exclude URL paths/query values, request/response bodies, headers, cookies, gRPC metadata/messages, and raw error/status/panic messages. They remain useful without trace access because service, operation, status and duration are explicit.

Runtime lifecycle events are `service.started` (runtime initialized, not a readiness assertion), `service.stopped`, `telemetry.export.failed`, and `telemetry.shutdown.failed`. Logs are emitted to stdout and collected from Docker by Alloy. The Docker socket is mounted read-only into Alloy so it can discover and read application containers.

Frontend RPC failures emit `dependency.failed` for search, profile, recommendation, user, reservation, review, and attractions. Events include `dependency.name`, the full RPC `operation`, numeric gRPC status, classified `error.type`, `outcome`, and `duration_ms`, correlated with the actual outbound client span. Cancellations are `info`/`canceled`, expected rejections are `warn`/`rejected`, and other failures are `error`/`error`. Successful calls rely on tracing and the existing HTTP completion event. Credentials, search inputs, hotel details, RPC payloads, and raw downstream error messages are excluded from these events; the legacy frontend search payload dumps have been removed.

## User service logging

The user service emits `authentication.accepted` (`info`/`success`), `authentication.rejected` (`warn`/`rejected`), and `authentication.failed` for RPC errors. Unknown users and incorrect passwords produce the same rejection event and retain the existing successful RPC response with `Correct=false`. Events include operation, duration, and active RPC trace/span IDs, without usernames, passwords, hashes, or raw errors. Canceled calls log at `info`; invalid requests at `warn`; timeouts and unavailable user data at `error`.

Credentials load from MongoDB into memory at startup. `user.data.loaded` reports the distinct loaded account count; `dependency.failed` identifies `mongodb_user_load` or `mongodb_user_seed` failures. Failed or partially decoded loads stop startup. Database and service startup/shutdown events also use structured fields and exclude connection strings and raw errors. The loader and seed operation have bounded contexts and dependency spans. This change preserves the existing seed insertion behavior.

User logging checks run with `go test -race -mod=vendor ./services/user ./cmd/user`. The optional real-MongoDB test requires `USER_TEST_MONGO_ADDR=localhost:27017` (or another reachable MongoDB address) and runs with `go test -race -mod=vendor ./services/user -run TestUserDataLoggingIntegration -count=1 -v`. It covers loaded, empty, and malformed records in a temporary database and preserves application credentials.

## Review service logging

The review service emits `review.lookup.completed` or `review.lookup.failed` for each lookup, with operation, outcome, duration, returned review count, `cache.status` (`hit`, `miss`, `error`, `invalid`, `disabled`, or `not_checked`), `cache_fallback`, and `cache_write_failed`. Empty review lists are normal `info`/`empty` outcomes. Invalid input is `warn`/`rejected`; cancellations are `info`/`canceled`; other lookup failures are `error`/`error`.

Cache and MongoDB errors emit `dependency.failed` on their actual dependency spans. Expected cache misses are not failures. Unavailable or corrupt caches fall back to MongoDB instead of panicking; invalid entries emit `cache.entries.invalid`. Cache write/encoding failures do not discard successfully loaded reviews. Database read/decoding failures return sanitized, classified RPC errors and are never cached. Empty results are cached as `[]`. MongoDB rating doubles permit the expected precision conversion to the protobuf's float32 field. Review content, guest names, hotel/review identifiers, image URLs, connection strings, and raw errors are excluded from application events. Startup, seed, and shutdown events also use structured fields; the existing seed insertion behavior is preserved.

Run `go test -race -mod=vendor ./services/review ./cmd/review` for regression checks, including actual gRPC requests and span correlation with controlled storage fixtures. The optional real-storage test requires `REVIEW_TEST_MONGO_ADDR` and `REVIEW_TEST_MEMC_ADDR`, and runs with `go test -race -mod=vendor ./services/review -run TestReviewStorageLoggingIntegration -count=1 -v`. It exercises database reads/decoding, cache round trips, corrupt cache fallback, empty results, and invalid database records using temporary data.

## Recommendation service logging

Recommendation lookups emit `recommendation.lookup.completed` or `recommendation.lookup.failed`, with operation, outcome, duration, candidate/returned hotel counts, and the allowlisted `recommendation.criterion` (`distance`, `rating`, `price`, or `invalid`). Empty results are normal `info`/`empty` outcomes. Unsupported criteria and invalid distance coordinates return `InvalidArgument` and log `warn`/`rejected`; cancellations log `info`/`canceled`; expired requests and unavailable recommendation data log `error`/`error`. Valid distance, rating, price, and tied-result behavior is preserved. Request coordinates, raw invalid criteria, hotel identifiers/details, connection strings, and raw errors are excluded from events.

The in-memory dataset loads once at startup. `recommendation.data.loaded` reports distinct hotel count; MongoDB read/decoding failures emit `dependency.failed` with operation `mongodb_recommendation_load` and stop startup without publishing partial data. Loading/seeding uses bounded contexts and dependency spans. Startup, seed, and shutdown events use structured fields; existing seed insertion behavior is preserved.

Run `go test -race -mod=vendor ./services/recommendation ./cmd/recommendation` for logging, ranking/tie, validation, correlation, and failure checks. The optional real-MongoDB test requires `RECOMMENDATION_TEST_MONGO_ADDR` and runs with `go test -race -mod=vendor ./services/recommendation -run TestRecommendationDataLoggingIntegration -count=1 -v`; it uses a temporary database to exercise loaded, empty, and malformed data.

## Attractions service logging

Restaurant, museum, and cinema RPCs emit `attractions.lookup.completed` or `attractions.lookup.failed`, with the allowlisted `attraction.category`, operation, outcome, duration, `hotel_found`, and returned attraction count. Empty nearby searches and missing hotels are normal `info`/`empty` results; missing hotels no longer trigger a search around zero coordinates. Invalid requests log `warn`/`rejected`; cancellations log `info`/`canceled`; unavailable indexes and database/decoding failures return sanitized, classified RPC errors and log `error`/`error`. The existing 10 km radius, five-result limit, and per-category indexes are preserved.

Hotel reads and startup index loads emit `dependency.failed` on MongoDB dependency spans, identifying the operation and category. Successful hotel/restaurant/museum/cinema index loads emit `attractions.index.loaded`, with category, record count, and duration. Index loading uses bounded contexts, checks decoding errors and coordinates, and stops startup on failure. Only spatial index fields are decoded. Startup, seed, and shutdown events also use structured fields; the existing three seeded collections and insertion behavior are preserved. Application events exclude hotel/attraction identifiers, coordinates, names, content, connection strings, and raw errors.

Run `go test -race -mod=vendor ./services/attractions ./cmd/attractions` for actual gRPC lookup logging, correlation, spatial radius/limit, and failure checks. The optional real-MongoDB test requires `ATTRACTIONS_TEST_MONGO_ADDR` and runs with `go test -race -mod=vendor ./services/attractions -run TestAttractionsStorageLoggingIntegration -count=1 -v`. It uses a temporary database for all four index types, empty/malformed data, and hotel lookup cases.

## Validation

Requires Go 1.24 or newer. The Docker image uses Go 1.25.1, and dependencies are pinned in `go.mod` and vendored.

```bash
go test -race -mod=vendor ./...
```

Tests cover incoming W3C parent context, an actual HTTP → gRPC client → gRPC server → dependency chain, parent sampling, identity metadata, error classification, query/body/header redaction, OTLP HTTP encoding, shutdown flushing, and an unavailable telemetry receiver. Logging tests cover concurrent JSON writes, UTC timestamps, identity, current/unsampled span IDs, HTTP success/rejection/failure/abort handling, unary and streaming gRPC completion, server-span correlation, severity and sensitive-data exclusion. Existing frontend and reservation regression tests remain included.
