# 1. Healthy control

**Purpose:** Check whether the agent can report no supported incident.

```sh
python3 experiments/run.py run --scenario healthy
```

Nothing is stopped, paused, or resource-limited. The incident window is simply
another observation window under the same workload.

Expected evidence:

- Hotel searches and restaurant reads return valid HTTP 200 responses.
- All ten application scrape targets remain available.
- Traces show the normal call path; startup history is outside the case window.

The runner requires at least 95% successful requests in baseline, incident, and
recovery. A healthy control does not establish that every unexercised endpoint
is healthy. Evaluate the agent on the supplied workload and time window.

Expected conclusion: **No incident supported in the observed workload.**
