# Demo

A Streamlit app for showing the agent live: pick an incident, watch the agent query
metrics, logs and traces, read its diagnosis, then reveal the injected cause next to what
the monitoring baselines concluded.

```sh
.venv/bin/python -m pip install -r demo/requirements.txt
.venv/bin/python -m streamlit run demo/app.py        # opens http://localhost:8501
```

The testbed must be running. The app runs the same agent as the evaluation, as a subprocess.

## Modes

- **Recorded incident:** a case from the test set or `experiments/artifacts/demo-cases/`.
  Each case shows what was injected, how strong it was, and the agent's evaluation record.
- **Saved run (instant replay):** replays a finished investigation without calling a model.
  Use it as a fallback if a live run is slow or goes wrong.
- **Custom symptom (live):** investigates the last N minutes of live traffic. It only makes
  sense while an experiment is generating traffic; the app warns when the window is idle.

Pick the model next to the Investigate button. GPT-6 Luna is the main-result model;
GPT-6.1 Terra is faster and more decisive. **Blind mode** (sidebar) hides fault names
until the reveal.

## Fresh incidents

Jaeger and Loki keep 7 days of data, so older cases cannot be investigated live. To record
new demo incidents:

```sh
demo/prepare_cases.sh      # duplicate calls + slow code in geo, about 15 minutes
```

Full-strength faults give the clearest results; mild ones sit close to normal noise, and the
agent may reasonably call them healthy.

## If something looks wrong

| You see | Why | Do this |
|---|---|---|
| "Inconclusive", no data | The window has no traffic (custom mode) | Use a recorded incident |
| Case marked "Expired" | Its traces and logs are older than 7 days | Run `prepare_cases.sh` |
| "Cause unresolved" | A cited number failed the agent's check | Rerun, or switch to the saved run |
| Missing API key | Key not in `.env` | Add `OPENAI_API_KEY` (or `RIGHTNOW_API_KEY`) |

Runs are saved under `experiments/artifacts/demo/`, with the full query audit.
