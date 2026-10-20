# Shared observability

Every service executable starts through `observability.Run`. The package initializes native OpenTelemetry tracing, installs W3C Trace Context and Baggage propagation, provides the same service identity to the console logger, and flushes queued spans after graceful HTTP/gRPC shutdown. Jaeger remains the trace backend; an OpenTelemetry Collector is not required for this first milestone.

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

The old OpenTracing/Jaeger SDKs and their environment variables have been removed. OTLP HTTP is supported by the currently running Jaeger image on its internal port 4318. Existing Jaeger trace data is preserved when restarting application services; restarting the in-memory Jaeger container loses it.

## Instrumentation contract

- `HTTPHandler` creates route-based server spans, extracts W3C parent context, and preserves the original application request. Query strings, credentials, bodies, and response payloads are not captured by the middleware. Application code can add selected safe attributes explicitly.
- `GRPCServerOption` and `GRPCClientOption` install the official OpenTelemetry stats handlers and consistent `error.type` classification. RPC messages are not captured.
- `StartDependency` creates a client span with `db.system.name`, `server.address`, and `dependency.name`. Pass the returned context to the dependency call, call `RecordError` with its result, then end the span.
- `ErrorType` classifies errors as `timeout`, `canceled`, `unavailable`, `invalid_argument`, `unauthenticated`, `permission_denied`, `not_found`, `conflict`, `resource_exhausted`, or `internal`. A Memcached miss is `cache_miss`; `RecordError` treats expected cache misses and absent MongoDB documents as normal dependency outcomes.
- `Logger(ctx)` returns a logger enriched with the current `trace_id` and `span_id`. Application-wide structured event logging and centralized log collection are subsequent milestones.

All ten services have native HTTP/gRPC instrumentation. Existing MongoDB/Memcached spans use the shared dependency helper. Database reads in the hotel-search path propagate their dependency context, including concurrent profile/rate lookups. No metrics SDK or log exporter is initialized in this milestone.

## Validation

Requires Go 1.24 or newer. The Docker image uses Go 1.25.1, and dependencies are pinned in `go.mod` and vendored.

```bash
go test -race -mod=vendor ./...
```

Tests cover incoming W3C parent context, an actual HTTP → gRPC client → gRPC server → dependency chain, parent sampling, identity metadata, error classification, query/body/header redaction, OTLP HTTP encoding, shutdown flushing, and an unavailable telemetry receiver. Existing frontend and reservation regression tests remain included.
