# Telemetry persistence and startup failure verification

Result: **PASS**, verified 2026-11-01T20:14:48.455780+00:00.

## Changes applied

- Pinned the existing Jaeger version (1.76.0) and enabled persistent Badger
  storage on the Compose `jaeger-data` volume. Writes are synced to disk.
- Set trace retention to seven days, configurable with `JAEGER_TRACE_RETENTION`.
- Allowed 30 seconds for application and Jaeger container shutdown.
- Added a ten-second reservation startup context and a correlated
  `mongodb_reservation_seed` dependency span. Database initialization errors
  return through the telemetry runtime; database disconnect has its own
  three-second timeout.
- Added subprocess regression tests for seed timeout and invalid MongoDB
  configuration, and included them in the observability CI job.

Configuration follows Jaeger's [Badger storage documentation](https://www.jaegertracing.io/docs/1.76/deployment/#badger---local-storage).

## Live verification

| Check | Result |
| --- | --- |
| Existing trace migration | 66 traces, 193 spans backed up and restored with original IDs |
| Graceful Jaeger restart | All 67 original/new traces and 218 span IDs remained readable |
| Jaeger container recreation | The same trace and span IDs remained readable using the named volume |
| Isolated reservation startup failure | Exit code 1 in 0.83 seconds; correlated timeout span stored in Jaeger |
| Failure lifecycle | `dependency.failed` preceded `service.stopped`, then `service.exit`; no telemetry export/shutdown error |
| Failure trace after Jaeger recreation | Still readable with the original span ID |
| Reservation database records | 30 bookings and 480 capacity records before and after application recreation; no records added |
| Delivery after storage change | All ten services passed traces, correlated Loki logs, request counters, duration histograms, and Prometheus target checks |

The new [hotel-search trace](http://localhost:16686/trace/39fe59d8b3566dda31dc8258ac4ef5c7)
contains 25 spans. The isolated
[startup failure trace](http://localhost:16686/trace/c180abe143b33c355ca35e6944614fec)
has span ID `7f129b0e720af58a`, operation `mongodb_reservation_seed`,
and `error.type=timeout`. The isolated failure used a short timeout against an
unavailable address in a temporary container; the running reservation service
and database remained available.

All ten services were exercised again with 12 HTTP requests, including login
rejection and invalid search input. The observed metric increases were:

| Service | Request count increase | Duration observation increase | Prometheus target |
| --- | ---: | ---: | --- |
| attractions | 3 | 3 | up |
| frontend | 12 | 12 | up |
| geo | 2 | 2 | up |
| profile | 5 | 5 | up |
| rate | 2 | 2 | up |
| recommendation | 3 | 3 | up |
| reservation | 2 | 2 | up |
| review | 1 | 1 | up |
| search | 2 | 2 | up |
| user | 6 | 6 | up |

## Automated checks

Passed:

```sh
go test -race -mod=vendor ./cmd/reservation ./observability ./services/reservation ./services/frontend
go vet -mod=vendor ./cmd/reservation ./observability
docker compose config --quiet
git diff --check
```

The new tests start the actual reservation main function in a subprocess,
force database initialization failure, and verify that an OTLP HTTP receiver
receives its error span before process exit. The dependency log must match
the exported trace/span IDs, and runtime shutdown must precede the exit event.

## Boundaries

The stack is left running. Persistence covers spans accepted by Jaeger and
lasts until retention expires or the named volume is removed. Abrupt application
SIGKILL can discard spans still buffered inside the application; receiver
outages can also cause drops after buffers/retries are exhausted. No abrupt
kill or host/disk failure was injected. The reservation failure container was
temporary; its lifecycle logs were captured directly for verification.

Existing in-memory traces were backed up to
`/tmp/hotel-jaeger-before-persistence.json` before the storage switch and
replayed into Badger. No booking was created by these checks.
