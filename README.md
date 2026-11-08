# Hotel Reservation RCA

A local agent that investigates exported metrics, logs, and traces from a hotel
reservation app. It runs with Ollama and `qwen3:14b`.

## Repository layout

```text
agent/              RCA investigation, model providers, reports, and agent tests
experiments/        Workloads, fault injection, telemetry export, and runner tests
  artifacts/        Local evidence bundles and diagnoses (ignored by Git)
hotel-reservation/  Go services, browser UI, Docker Compose, and observability
docs/               Project notes and presentation material
```

The Python tools run from the repository root. The experiment runner locates the
Compose project in `hotel-reservation/` independently of the current directory.

## Try the agent

You need Python 3.10+ and Ollama running. The local agent needs no Python packages
or API key. Docker is needed only to collect new experiments.

From the repository root, use the saved cache-outage experiment on this machine:

```sh
# Skip this if the model is already downloaded.
ollama pull qwen3:14b

# Check the evidence without calling the model.
python3 agent/agent.py experiments/artifacts/20261101T213737Z-091d94e894137fae39353c7b --dry-run

# Run one investigation.
python3 agent/agent.py experiments/artifacts/20261101T213737Z-091d94e894137fae39353c7b --provider ollama --model qwen3:14b --verbose
```

Open the Ollama app first, or run `ollama serve` in another terminal. The agent
prints the path to `diagnosis.md` when it finishes. Results go into a new
`diagnoses/<timestamp>/` directory within the experiment; previous results stay
intact. Investigations can take several minutes.

`--verbose` shows prompts, model replies, tool requests, retrieved evidence, and
validation feedback in the terminal after each call completes. Omit it for just
turn counters. The full conversation is also saved in `transcript.json`.

Saved experiments are local, ignored files. On a fresh checkout, collect a case
using the [experiment guide](experiments/README.md) first.

- [Agent guide](agent/README.md): other saved cases, options,
  results, and troubleshooting.
- [Application guide](hotel-reservation/README.md): Docker services and telemetry.
- [Experiment guide](experiments/README.md): collect evidence,
  compare against ground truth, and restore interrupted faults.
- [Agent internals](agent/design.md): tools, context
  limits, and evidence checks.

To run the offline Python checks from the repository root:

```sh
python3 -B -m unittest discover -s agent -p 'test_*.py'
python3 -B -m unittest discover -s experiments -p 'test_*.py'
```
