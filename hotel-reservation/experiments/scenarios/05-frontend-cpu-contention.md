# 5. Frontend CPU contention

**Known cause:** CPU contention in the `frontend` container's cgroup.

```sh
python3 experiments/run.py run --scenario frontend-cpu-contention
```

The runner temporarily sets a 0.25-core quota and starts one bounded Python CPU
worker inside the frontend container. It restores an unlimited quota and stops
the owned worker during recovery. Existing finite CPU limits cause refusal.

Expected evidence:

- `cgroup_cpu_limit_cores{service_name="frontend"}` reports 0.25.
- Frontend throttling counters increase during the incident.
- Request latency can rise on both routes; the frontend can remain available.
- Cgroup CPU includes the worker, while Go-process CPU describes the application alone.

Validation requires the quota sample and increasing throttling. HTTP errors or
a particular slowdown are not guaranteed; use measured baseline/incident p95.
This is container CPU contention, not an injected hot loop in Go application code.

Expected conclusion: **Frontend cgroup CPU contention/throttling**, with observed impact stated.
