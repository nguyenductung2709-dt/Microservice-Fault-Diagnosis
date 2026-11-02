# 2. Profile cache outage

**Known cause:** `memcached-profile` is unavailable.

```sh
python3 experiments/run.py run --scenario profile-cache-outage
```

The runner stops the cache after a healthy baseline and starts the same
container during recovery. MongoDB and the profile service remain running.

Expected evidence:

- Profile `dependency.failed` events name `memcached-profile`.
- Profile logs show cache fallback; traces contain cache failures and database reads.
- Profile attempts a MongoDB fallback; requests may succeed or reach the client timeout.

The default Memcached timeout is two seconds. Cache reads and later cache fills
can exceed the runner's three-second request budget, even when MongoDB is healthy.
That makes a cache outage capable of disrupting requests despite fallback logic.

Validation requires an incident cache-failure event and healthy baseline/recovery.
HTTP failures are not required. If Docker changes the cache's IP on start,
recovery refreshes the profile application's cached connection addresses.

Expected conclusion: **Profile-cache availability failure handled by database
fallback**, with impact qualified using the observed latencies and outcomes.
