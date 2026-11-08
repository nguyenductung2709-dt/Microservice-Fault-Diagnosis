# 4. Attractions database outage

**Known cause:** `mongodb-attractions` is unavailable.

```sh
python3 experiments/run.py run --scenario attractions-db-outage
```

The runner stops the database after the baseline and restarts the same
container/volume during recovery. Restaurant lookups read MongoDB on each call,
so cache warmth cannot hide this fault. No records are changed by the workload.

Expected evidence:

- Restaurant reads fail or time out while hotel searches continue working.
- Attractions `dependency.failed` events name `mongodb-attractions`.
- MongoDB dependency spans fail; native database logs show shutdown/restart.
- The attractions application can remain scrapeable throughout the outage.

Validation requires database-failure logs, affected restaurant requests, and
healthy baseline/recovery. Application errors are symptoms; distinguish the
running attractions service from its unavailable database.

Expected conclusion: **Attractions database unavailable**, disrupting restaurant reads.
