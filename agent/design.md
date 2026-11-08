# Agent internals

For setup, commands, output files, and troubleshooting, see the [agent guide](README.md).
For experiment validation and ground truth, see the [experiment guide](../experiments/README.md).

The Python agent uses a read-only tool loop over saved evidence. It begins with
`prompt.md`, an inventory, and an observation overview, then retrieves original
records with `read_evidence` and `read_trace`. Each case has a fresh conversation.
It has no framework, live backend access, or automatic grading.

The local adapter calls Ollama's native `/api/chat` using Python's standard
library. The optional OpenAI adapter uses the Responses API.

## Investigation and report checks

Each experiment gets a fresh conversation and at most 12 API calls, including the
final diagnosis; adjust with `--max-turns`. A conservative context check stops the
run rather than silently discarding evidence. For an unchanged conversation
prefix it uses Ollama's reported input-token count, bounds newly appended content
by bytes, and reserves template headroom and output tokens. Reintroduced/changed
tool definitions add a separate byte bound; changed models or message prefixes
fall back to a bound on the entire prompt. If it is exceeded, rerun with a
larger `--ollama-context` (which uses more memory), smaller `--page-chars`, or a
smaller investigation budget. Single oversized records are still returned whole.
Output-token exhaustion also fails explicitly instead of publishing partial text.

The overview groups warning/error/failure log events by service, event, and
dependency, and points to their first and last original record indices. It also
lists HTTP 5xx request counters and unavailable scrape targets with their observed
samples. This discovery step uses only the supplied exports, never scenario names
or control labels. Counts and candidates are observations, not causal conclusions;
the model must read original records and compare times before citing them.
Request-error groups are listed first to encourage following a failed request,
including downstream warning events that may contain the underlying failure.

`read_trace` follows a log's trace ID and returns the exported parent graph with
service names, operation names, timestamps, durations, dependency/error tags, and
events, plus paged original spans. Graph entries are projections with original
record indices; use the original-span pages for fields absent from the graph.
Trace warnings and missing parents still limit causal conclusions.
Trace results include observed HTTP outcomes and UTC start times so a successful
fallback trace is distinguishable from a failed-request trace.
Graph durations use milliseconds; original Jaeger records retain microseconds.
Only one trace view is delivered per model turn to bound batched context growth;
additional traces can be requested on subsequent turns.
Service/dependency summaries list participating span indices separately from
indices with recorded errors. Participation is not proof of impact, and an empty
error list is not proof of overall health.

Evidence pages retain original records and add readable UTC timestamps and
decoded JSON log fields. Counter pages include reset-aware changes between
samples. Duration sums are paired with matching duration-count label sets to
compute interval means when counts increase and neither counter resets. These
means are not percentiles; cumulative sums alone do not establish latency.

The loop blocks identical repeated empty searches. Before accepting a report,
it requires inspection of an original failure log when such logs exist and
correlation of an inspected failure log with its exported trace, when available.
When failed-request logs exist, it additionally requires reading one and following
its exported trace; a successful fallback trace alone does not satisfy that check.
Tool results list unfinished inspection checks in `next_required`.
When the overview identifies metric candidates, the report must inspect at least
one of those records; reading an unrelated baseline series is insufficient.
If failure logs explicitly record fallback, the report must inspect an original
example (pointed to by `fallback_example_index`) before claiming fallback was absent.
Ollama's final response uses a JSON schema: incident status, proposed component,
mechanism category, confidence, inspected record references, and uncertainty.
The selected component must occur in its cited records. Software renders source
observations, including exact operations, error messages, timestamps, HTTP
statuses, fallback flags, and metric samples. It supplements selected evidence
with inspected fallback records, failures in the relevant trace, and sibling
database operations. Thus an EOF read is not rewritten as a timeout write, and
an HTTP 200 span is not described as HTTP 500 by generated prose. The hypothesis
and confidence remain model judgments and need evaluation against ground truth.

The OpenAI adapter retains Markdown generation with exact references such as
`[logs.json:324]`. Unseen indices, ranges, and noncanonical references trigger a
repair turn. Narrow checks also reject hypothetical wording for an explicitly
observed fallback and exact EOF/connect-timeout claims absent from cited records.
These do not constitute a general semantic verifier. Nonempty evidence requires
citations. Exhausting the budget with unresolved checks fails and preserves the
audit instead of publishing an unvalidated diagnosis.
Rejected drafts remain marked in `transcript.json` but are excluded from later
model requests so unsupported prose does not become conversational evidence.
After an empty model reply, the loop deterministically retrieves one missing
observation using the same read-only tools: a failed-request/failure log, an
overview metric candidate, or the correlated exported trace. Each recovery action
appears as a `recovery-*` tool call in the transcript and in metadata. Once required
inspection is complete, the next call requests a diagnosis with tools disabled.
Recovery stays within the original call budget and uses no control labels. Raw
Ollama assistant messages are retained in metadata for adapter diagnostics.

## Access and record references

The agent loads only the four named files in `agent_input/` and rejects evidence
file symlinks. Its model has no shell, arbitrary file reader, repository access,
or control-file tool. Experiment directory names are not sent to the model.
These are application-level access limits, not an OS sandbox. Check experiment
validation separately before using a diagnosis for evaluation.

Tool searches combine terms with case-insensitive AND matching. Plain terms
search record JSON; `field:value` filters match exact field values, including
`service`, `event`, `level`, `dependency`, `trace_id`, and metric label keys.
For example, `contains: ["service:catalog", "level:warn"]` finds warning logs for
that service. Use separate calls for different metric names. Terms containing
colons that do not name recognized fields retain literal matching.
Metrics and logs retain their original zero-based record indices. Traces are
flattened into spans with resolved `service_name`; their indices refer to that
flattened list, so trace citations also include trace and span IDs. Pages report
matching counts and the next offset; no metric samples or span fields are
silently truncated. Evidence selection, diagnosis accuracy, and citation
support still require review against the original observations and the
separate ground truth, as described above.

The adapters follow the official documentation on
[Ollama tool calling](https://docs.ollama.com/capabilities/tool-calling) and
[OpenAI function calling](https://developers.openai.com/api/docs/guides/function-calling).

## Offline checks

From the repository root (no SDK, API key, Docker, or Ollama needed):

```sh
python3 -B -m unittest discover -s agent -p 'test_*.py' -v
```
