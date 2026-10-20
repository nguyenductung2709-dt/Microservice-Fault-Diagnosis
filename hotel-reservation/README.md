# Hotel Reservation

The application implements a hotel reservation service, build with Go and gRPC, and starting from the open-source project https://github.com/harlow/go-micro-services. The initial project is extended in several ways, including adding back-end in-memory and persistent databases, adding a recommender system for obtaining hotel recommendations, and adding the functionality to place a hotel reservation. 

<!-- ## Application Structure -->

<!-- ![Social Network Architecture](socialNet_arch.png) -->

Supported actions: 
* Get profile and rates of nearby hotels available during given time periods
* Recommend hotels based on user provided metrics
* Place reservations

## Pre-requirements
- Docker
- Docker-compose
- luarocks (apt-get install luarocks)
- luasocket (luarocks install luasocket)

## Running the hotel reservation application
### Before you start
- Install Docker and Docker Compose.
- Make sure exposed ports in docker-compose files are available
- Consider which platform you want to use (docker-compose/openshift/kubernetes)
    - Build the required images using the proper method
        - In case of docker-compose => docker-compose build
        - In case of Openshift => run the build script according to the readme.
        - In case of kubernetes => run the build script according to the readme.

### Running the containers
##### Docker-compose
Start docker containers by running `docker compose up -d`. All images will be pulled from Docker Hub. In order to run `docker compose` with images built from the `Dockerfile`, run `docker compose up -d --build`.

The frontend is available at http://localhost:5001. The host port defaults to 5001 to avoid conflicts with local services on port 5000. To choose another host port, run `HOTEL_HTTP_PORT=5002 docker compose up -d --build`. The frontend continues to listen on port 5000 inside Docker; use the chosen host port for local API requests and workload generation.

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

All ten executables use the shared [observability package](observability/README.md) for resource identity, HTTP/gRPC context propagation, dependency spans, error classification, and graceful shutdown. OpenTracing, the Jaeger client SDK, `JAEGER_ENDPOINT`, `JAEGER_SAMPLE_RATIO`, and the old Jaeger address CLI flags have been retired. Legacy Kubernetes/OpenShift manifests must provide the new OTLP endpoint environment variable for their deployment; the updated Compose configuration provides it automatically.

Open http://localhost:16686 to view traces. Make a request in the frontend, refresh Jaeger, select **frontend** under **Service**, and choose **Find Traces**. A hotel search spans frontend, search, geo, rate, reservation, and profile. Other services appear after requests that use them. Traces are stored in memory in this configuration and are lost when Jaeger restarts.

##### Openshift
Read the Readme file in Openshift directory.

##### Kubernetes
Read the Readme file in Kubernetes directory.

#### workload generation
```bash
../wrk2/wrk -D exp -t <num-threads> -c <num-conns> -d <duration> -L -s ./wrk2/scripts/hotel-reservation/mixed-workload_type_1.lua http://x.x.x.x:5000 -R <reqs-per-sec>
```

### Questions and contact

You are welcome to submit a pull request if you find a bug or have extended the application in an interesting way. For any questions please contact us at: <microservices-bench-L@list.cornell.edu>
