#!/usr/bin/env bash
# Record fresh demo incidents shortly before a presentation.
#
# Jaeger and Loki keep 7 days of data, so a live investigation needs a recent
# window. Each scenario takes about 7 minutes and lands in
# experiments/artifacts/demo-cases/, which the demo lists first.
#
#   demo/prepare_cases.sh                       # default scenarios below
#   demo/prepare_cases.sh rate-cache-latency    # or name your own
set -euo pipefail
cd "$(dirname "$0")/.."

scenarios=("$@")
if [ ${#scenarios[@]} -eq 0 ]; then
  # Duplicate calls: no monitoring method names it; the agent got 6/6 at full strength.
  # Slow code: the fault family added after the agent was frozen; the agent got 6/6 on the plain version.
  scenarios=(search-duplicate-rates geo-extra-computation)
fi

for scenario in "${scenarios[@]}"; do
  echo "== Recording $scenario"
  .venv/bin/python -B experiments/run.py run --scenario "$scenario" --split-override demo \
    --output experiments/artifacts/demo-cases || echo "!! $scenario failed validation; rerun it"
done
echo "Done. Start the demo: .venv/bin/python -m streamlit run demo/app.py"
