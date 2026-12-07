# Results data

The scored evaluation outputs behind the tables in the [main README](../README.md#4-results).
Raw telemetry and agent transcripts are not included (about 1 GB). These files are what
`agent/evaluate.py` produced from them.

| README table | File |
|---|---|
| Agent vs. monitoring baselines | `test-set/summary.json`, `by_split` → `structured` (agent), `monitor-alerts` (alert rules), `monitor-correlation` (correlation ranking) |
| Right cause by fault type | the same groups, `by_mechanism` |
| Different LLMs, GPT-6 Luna row | `test-set/` |
| Different LLMs, other rows | `models/<model>/summary.json`, `by_split` → `structured` |

`dashboard.html` shows the same data as an interactive page, one row per run.

## Files

Each evaluation folder holds:

- **`summary.json`**: aggregate counts per method (`by_split`, `by_collection`, with 95%
  intervals) and one record per run (`runs`): case, scenario, expected mechanism, scores,
  model, tokens and duration.
- **`runs.json`**: the list of runs executed (case, method, output folder).
- **`judgements.json`**: the LLM judge's verdict and rationale on whether each agent report
  named the right cause.
- **`review.json`**: each report's claims next to the expected answer, laid out for manual
  checking.

`test-set/cases.json` lists the 35 test incidents: scenario, collection, and whether a fault
was present.

## How the numbers are computed

- **Right cause**: `fault_mechanism_correct / fault_runs`. For the agent this is the LLM
  judge's verdict; for the baselines it is a rule on the mechanism family they report.
- **Right service**: `service_localized / fault_runs`, by rule (first service named).
- **False alarms**: share of healthy incidents not reported as healthy, `1 − control_correct`.
  For GPT-6 Luna and GPT-6.1 Terra this equals the share reported as degraded. For the
  smaller models it also counts reports that were invalid or left unresolved.
- **GPT-6 Luna** ran 3 times per incident (105 runs); the counts are summed over runs, so
  62 / 78 fault runs = 79%. The other models ran once (35 runs).

Paths inside the files (`case`, `output`) point to `experiments/artifacts/`, which is not
committed.
