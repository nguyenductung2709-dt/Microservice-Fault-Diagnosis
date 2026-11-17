# Experiments

Records reproducible incidents on the [hotel reservation testbed](../hotel-reservation/):
drive traffic, inject a reversible fault, export the telemetry, and check that the fault
had the intended effect. Each recording is a **case** the agent and baselines are scored on.

```sh
.venv/bin/python -B experiments/run.py list                          # scenarios
.venv/bin/python -B experiments/run.py run --scenario rate-cache-churn
.venv/bin/python -B experiments/run.py recover <case>                # undo an interrupted fault
```

## One recording

```mermaid
flowchart LR
    warmup["Warm-up<br/>20 s"] --> baseline["Baseline<br/>120 s"] --> incident["Fault active<br/>120 s"] --> recovery["Recovery<br/>120 s"] --> export["Export telemetry<br/>and validate"]
```

Traffic defaults to 60 requests/s to `GET /hotels` and `POST /restaurants`. Use
`--baseline-seconds 60 --recovery-seconds 180` for the shifted timing variant.
A case counts only if its validation passes (traffic kept up, telemetry complete,
and fault-specific checks such as "rate cache reads got slower").

## Fault families

| Fault | How it is injected |
|---|---|
| Database / cache latency | delay on a TCP hop (`*-db-hop`, `rate-memc-hop`) |
| Cache churn | a helper keeps deleting cached keys |
| CPU limit | a small CPU quota on a container |
| Duplicate calls | policy file: search repeats `rate.GetRates` |
| Lock contention | policy file: reservation holds a lock longer |
| Extra computation | policy file: geo does CPU-bound work per lookup |
| Decoy | CPU throttling on `review`, which the traffic does not use |
| Controls | no fault, or a traffic-mix change: the correct answer is "no incident" |

Every fault expires on its own, so an interrupted run cannot leave it behind.

## Case layout

```
<case>/
  agent_input/   incident.json   symptom and time window (all the agent is given)
                 *.json.gz       exported metrics, logs, traces (used by the baselines)
  control/       ground_truth.json   injected fault, expected answer, validation (private)
                 recovery.json       fault journal for `recover`
```

## Splits

- **Dev** (`artifacts/dev-v1`): cases the agent was tuned on.
- **Test** (`artifacts/heldout-v1` to `v4`): four collections recorded separately;
  collection 4 is a fault family added after the agent was frozen.
  `artifacts/tests/` links all 35 validated test cases together.

Scoring is in [`agent/evaluate.py`](../agent/evaluate.py).
