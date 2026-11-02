# 3. Rate service stall

**Known cause:** The `rate` container is paused.

```sh
python3 experiments/run.py run --scenario rate-service-stall
```

Docker freezes the service process without deregistering it from Consul. The
runner unpauses the same process during recovery; no seed routine is rerun.

Expected evidence:

- Hotel searches fail or reach the three-second client timeout.
- The rate scrape target becomes unavailable; other service targets remain useful.
- Search/frontend dependency spans and logs show downstream cancellation/errors.
- Restaurant reads provide an unaffected comparison route.

Validation requires both request impact and a rate scrape failure. A missing
rate metric is an observation gap, not a zero CPU/latency measurement. Server
logs or spans may arrive after unpause, so inspect cross-window traces too.

Expected conclusion: **Rate service unavailable or unresponsive**, disrupting hotel
search. Application telemetry alone cannot establish that Docker paused the
process rather than a network failure causing its unavailability.
