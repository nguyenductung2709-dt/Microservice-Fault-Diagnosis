# Hotel reservation testbed

The microservice app the RCA agent investigates, based on DeathStarBench's hotel
reservation benchmark with added telemetry and fault-injection hooks.

```sh
docker compose --project-directory hotel-reservation up -d
```

## Architecture

```mermaid
flowchart LR
    client(["Client"]) -->|HTTP| frontend

    subgraph services["Services (gRPC)"]
        frontend --> search & reservation & profile & recommendation & user & review & attractions
        search --> geo & rate
    end

    subgraph data["Datastores"]
        mgeo[("mongodb-geo")]
        crate[("memcached-rate")]
        mrate[("mongodb-rate")]
        cprofile[("memcached-profile")]
        mprofile[("mongodb-profile")]
        cres[("memcached-reserve")]
        mres[("mongodb-reservation")]
        others[("mongodb / memcached for<br/>recommendation, user,<br/>review, attractions")]
    end

    geo --> mgeo
    rate -->|rate-memc-hop| crate
    rate -->|rate-db-hop| mrate
    profile --> cprofile
    profile -->|profile-db-hop| mprofile
    reservation --> cres & mres
    recommendation & user & review & attractions --> others
```

`GET /hotels` calls search (which calls geo and rate), then reservation, then profile.
The labelled `*-hop` links are TCP proxies used to inject network delay.

## Observability

```mermaid
flowchart LR
    services["All services"] -->|traces, OTLP| jaeger
    services -->|metrics, scraped on :9464| prometheus
    services -->|JSON logs| alloy["Alloy"] --> loki
    subgraph backends["Monitoring backends"]
        jaeger[("Jaeger")]
        prometheus[("Prometheus")]
        loki[("Loki")]
    end
    backends --> agent["RCA agent"]
    backends --> grafana["Grafana"]
```

The agent reads only these three backends, read-only. Jaeger and Loki keep 7 days of data.

Fault injection is described in [`experiments/`](../experiments/).
