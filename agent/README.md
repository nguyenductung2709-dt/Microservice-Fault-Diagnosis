# Run the RCA agent

The agent investigates one saved evidence bundle using Ollama and `qwen3:14b` by
default. You need Python 3.10+ and the Ollama app or `ollama serve` running. Local
investigations use Python's standard library: no pip install or API key is needed.
Docker can be stopped when investigating saved evidence.

All commands below run from the repository root.

## Start with one case

```sh
ollama pull qwen3:14b  # Once, if not already downloaded.

python3 agent/agent.py experiments/artifacts/20261101T213737Z-091d94e894137fae39353c7b --dry-run
python3 agent/agent.py experiments/artifacts/20261101T213737Z-091d94e894137fae39353c7b --provider ollama --model qwen3:14b --verbose
```

The first command validates the input files and prints an inventory without
calling a model or writing files. The second investigates the case and prints
the report path. Allow several minutes for an investigation.

`--verbose` displays prompts, model replies, tool calls, returned evidence, and
validation feedback on stderr. Replies appear after each call completes; tokens
are not streamed. Model replies are drafts until the report passes validation.
Omit the flag for only turn counters. `transcript.json` retains the full audit
with either setting. Verbose mode does not enable the model's thinking mode.

These original cases are available in the current workspace under
`experiments/artifacts/`:

| Case | Run directory |
| --- | --- |
| Healthy | `20261101T213615Z-30f7eb38b5defbfc2d494ae2` |
| Profile cache outage | `20261101T213737Z-091d94e894137fae39353c7b` |
| Rate service stall | `20261101T213859Z-182616f71b6fdad6b7e43d47` |
| Attractions database outage | `20261101T214021Z-0e052e7adde45353511dbf75` |
| Frontend CPU contention | `20261101T214143Z-0de2237139478d9fc8d7f6fb` |

There are also 15 repeat cases under `experiments/artifacts/repeatability-20261102/`.
Artifacts and diagnoses are ignored by Git. On a fresh checkout, use the
[experiment guide](../experiments/README.md) to collect a bundle first.

## Read the result

Results default to `<run>/diagnoses/<UTC timestamp>/`:

| File | Contents |
| --- | --- |
| `diagnosis.md` | Assessment, proposed cause, evidence, confidence, and limitations |
| `diagnosis.json` | Ollama hypothesis and source-rendered observation records |
| `metadata.json` | Model, usage, input hashes, inspected indices, and rejected reports |
| `transcript.json` | Model responses, tool queries, and retrieved records |
| `overview.json` | Evidence-derived log groups and metric candidates |

Every invocation creates a new result directory. `--output PATH` selects another
new directory; existing results are never overwritten. Failed investigations
retain their metadata and transcript without publishing a diagnosis.

The current agent can give incorrect or inconclusive diagnoses, particularly
for rate stalls and CPU contention. Compare the report against the separate
`control/ground_truth.json`, including `validation.passed`, after it finishes.
See the [evaluation instructions](../experiments/README.md#evaluate-the-agent). The model gets
only the four files in `agent_input/`; it has no control-file or shell tool.

## Options and batches

The input can be a run directory or its `agent_input/` directory. To investigate
every bundle below a directory sequentially:

```sh
python3 agent/agent.py experiments/artifacts/repeatability-20261102 --all --dry-run
python3 agent/agent.py experiments/artifacts/repeatability-20261102 --all
```

A batch can take around an hour for 15 cases on this machine. It continues after
case failures and exits nonzero if any case fails.

Defaults for the 24 GB Apple Silicon Mac are `qwen3:14b`, a 32,768-token context,
2,048 output tokens per call, thinking disabled, 2,000 characters per evidence
page, and at most 12 calls per experiment.

| Option | Purpose |
| --- | --- |
| `--model NAME` | Select another downloaded model; also `RCA_MODEL` |
| `--ollama-url URL` | Select a server; also `OLLAMA_HOST`, default `http://localhost:11434` |
| `--ollama-context N` | Change context size; larger values use more memory |
| `--ollama-output-tokens N` | Change the output budget per call |
| `--page-chars N` | Change the target evidence page size |
| `--max-turns N` | Change the total call budget |
| `--output PATH` | New result directory, or batch parent mirroring input paths |
| `--verbose` | Display the conversation and tool exchanges after each turn |

Use `python3 agent/agent.py --help` for all options. `RCA_PROVIDER` can
override the default provider; pass `--provider ollama` to select it explicitly.

## Troubleshooting

- Connection failure: open Ollama or start `ollama serve`. Check the server URL.
- Missing model: run `ollama pull qwen3:14b` and check `ollama list`.
- Slow investigation: check `ollama ps` for GPU allocation and close other
  memory-heavy apps.
- Context limit: try a smaller `--page-chars`, a smaller call budget, or a larger
  `--ollama-context` if memory permits. Oversized individual records stay whole.
- No published diagnosis: read the terminal error and the saved metadata and
  transcript. Inspection checks or output-token exhaustion can reject a result.

## Optional OpenAI provider

```sh
python3 -m pip install -r agent/requirements.txt
export OPENAI_API_KEY='your-api-key'
python3 agent/agent.py experiments/artifacts/<run> --provider openai
```

Replace `<run>` with a run directory. This uses the Responses API and defaults
to `gpt-4.1`; choose another compatible model with `--model`. It sends the prompt,
inventory, and retrieved evidence to OpenAI and incurs normal account charges.
The OpenAI adapter produces Markdown rather than `diagnosis.json`.

See [agent internals](design.md) for retrieval, context management, and
the limits of evidence validation.

## Offline tests

```sh
python3 -B -m unittest discover -s agent -p 'test_*.py' -v
```
