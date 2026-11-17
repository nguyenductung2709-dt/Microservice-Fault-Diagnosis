"""Interactive demo: give the RCA agent a symptom and time window, watch it investigate, read its diagnosis.

Run from the repository root (the testbed must be running and retain the chosen window):

    .venv/bin/python -m streamlit run demo/app.py

The app launches the unchanged agent (agent/agent.py) as a subprocess, exactly as evaluations do.
Recorded cases reveal their injected cause only after the run, next to the monitoring baselines.
"""

import datetime
import html
import json
import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(1, str(Path(__file__).resolve().parents[1] / 'agent'))

import streamlit as st

import baselines
from runner import DEMO_RUNS, ROOT, recorded_cases, run_agent
from scoring import localization, mechanism_family

# The evaluated configuration comes first; the others are for comparison only.
MODELS = {
    'gpt-6-luna': ('GPT-6 Luna', 'Main result · OpenAI', None),
    'gpt-6.1-terra': ('GPT-6.1 Terra', 'Stronger OpenAI tier', None),
    'gpt-6-sol': ('GPT-6 Sol', 'Larger OpenAI tier', None),
    'rightnow:deepseek-v4-1-flash': ('DeepSeek V4.1 Flash', 'Open model · RightNow AI', 'RIGHTNOW_API_KEY'),
    'rightnow:glm-5-3-flash': ('GLM 5.3 Flash', 'Open model · RightNow AI', 'RIGHTNOW_API_KEY'),
    'rightnow:qwen3-8-27b': ('Qwen3.8 27B', 'Open model · RightNow AI', 'RIGHTNOW_API_KEY'),
}
TOOL_KIND = {'query_metrics': 'metrics', 'aggregate_metrics': 'metrics', 'summarize_timeseries': 'metrics',
             'query_logs': 'logs', 'aggregate_logs': 'logs', 'compare_log_distribution': 'logs',
             'find_traces': 'traces', 'get_trace': 'traces', 'compare_trace_paths': 'traces',
             'compare_dependency': 'dependency', 'discover_schema': 'schema'}
PER_RUN_TOKENS = (210_000, 13_000)  # typical input/output tokens of one investigation

CSS = """
<style>
:root { --accent: #2a78d6; --line: rgba(128,128,128,.22); --fill: rgba(128,128,128,.07);
  --good: #2f9e55; --bad: #d64545; }
.block-container { padding-top: 2.4rem; max-width: 1100px; }
button[kind="primary"] { background: var(--accent); border-color: var(--accent); }
button[kind="primary"]:hover { background: #2368bd; border-color: #2368bd; }
/* Streamlit's built-in controls use its default red; rotate them to the same blue in both themes. */
[data-testid="stSlider"] [data-baseweb="slider"], [data-testid="stRadio"] [role="radiogroup"] label > div:first-child,
[data-testid="stCheckbox"] label > div:first-child { filter: hue-rotate(212deg) saturate(.9); }
[data-testid="stDecoration"], [data-testid="stAppDeployButton"], .stDeployButton { display: none; }
.hero { padding: 4px 0 18px 0; margin-bottom: 8px; border-bottom: 1px solid var(--line); }
.hero h1 { font-size: 1.85rem; font-weight: 650; letter-spacing: -.01em; margin: 0 0 6px 0; padding: 0; }
.hero p { margin: 0; opacity: .72; font-size: 1.02rem; max-width: 760px; }
.hero .sources { margin-top: 8px; font-size: .82rem; opacity: .55; letter-spacing: .02em; }
.step { font-size: .74rem; font-weight: 650; letter-spacing: .12em; text-transform: uppercase;
  opacity: .55; margin: 26px 0 6px 0; }
.card { border: 1px solid var(--line); border-radius: 12px; padding: 16px 20px; margin: 8px 0 12px 0; }
.card h4 { margin: 0 0 10px 0; font-size: .95rem; font-weight: 650; }
.card dl { display: grid; grid-template-columns: 170px 1fr; gap: 8px 18px; margin: 0; font-size: .93rem; }
.card dt { opacity: .55; }
.card dd { margin: 0; line-height: 1.5; }
.symptom { border-left: 3px solid var(--accent); padding: 10px 16px; background: var(--fill);
  border-radius: 0 8px 8px 0; font-size: 1.05rem; line-height: 1.5; }
.symptom .meta { font-size: .84rem; opacity: .6; margin-top: 6px; }
.feed { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: .8rem; }
.feed-row { display: flex; gap: 14px; align-items: baseline; padding: 5px 0; border-bottom: 1px solid var(--line); }
.feed-row .id { opacity: .45; min-width: 64px; }
.feed-row .kind { opacity: .5; min-width: 78px; text-transform: uppercase; font-size: .7rem; letter-spacing: .08em; }
.feed-row .tool { font-weight: 600; min-width: 180px; }
.feed-row .detail { opacity: .65; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.feed-row.err .tool { color: var(--bad); }
.verdict { display: flex; gap: 28px; align-items: flex-end; flex-wrap: wrap; }
.verdict .label { font-size: .72rem; text-transform: uppercase; letter-spacing: .1em; opacity: .5; }
.verdict .value { font-size: 1.45rem; font-weight: 650; margin-top: 2px; }
.verdict .value.degraded { color: var(--bad); } .verdict .value.healthy { color: var(--good); }
.mechanism { line-height: 1.6; font-size: 1rem; margin: 4px 0 4px 0; }
table.cmp { width: 100%; border-collapse: collapse; font-size: .92rem; }
table.cmp th { text-align: left; font-size: .72rem; text-transform: uppercase; letter-spacing: .08em; opacity: .55;
  font-weight: 600; padding: 8px; border-bottom: 1px solid var(--line); }
table.cmp td { padding: 10px 8px; border-bottom: 1px solid var(--line); vertical-align: top; }
table.cmp tr.agent td { background: var(--fill); }
table.cmp tr.agent td:first-child { font-weight: 650; }
table.cmp td:first-child, table.cmp th { white-space: nowrap; }
.ok { color: var(--good); font-weight: 600; } .bad { color: var(--bad); font-weight: 600; }
.muted { opacity: .55; }
code { font-size: .88em; }
</style>
"""


def live_requests(minutes):
    """/hotels requests Prometheus saw in the last N minutes, or None if it cannot be reached."""
    import urllib.parse
    import urllib.request
    url = os.environ.get('PROMETHEUS_URL', 'http://127.0.0.1:9090')
    query = f'sum(increase(http_server_request_count_total{{http_route="/hotels"}}[{int(minutes)}m]))'
    try:
        with urllib.request.urlopen(f'{url}/api/v1/query?' + urllib.parse.urlencode({'query': query}), timeout=5) as response:
            result = json.loads(response.read())['data']['result']
        return round(float(result[0]['value'][1])) if result else 0
    except (OSError, ValueError, KeyError, IndexError):
        return None


def model_name(model):
    return MODELS.get(model, (model or 'unknown model',))[0]


def esc(text):
    return html.escape(str(text or ''))


def esc_code(text):
    """Escape text and render `backticked` spans as inline code."""
    import re
    return re.sub(r'`([^`]+)`', r'<code>\1</code>', esc(text))


def prices():
    try:
        return json.loads((ROOT / 'agent/model_prices.json').read_text())
    except (OSError, ValueError):
        return {}


def run_cost(model, usage):
    price = prices().get(model)
    if not price or price.get('input') is None:
        return None
    total = 0.0
    for u in usage:
        cached = u.get('cached_input_tokens') or 0
        total += ((u['input_tokens'] - cached) * price['input'] + cached * (price.get('cached_input') or price['input'])
                  + u['output_tokens'] * price['output']) / 1e6
    return total


def feed_row(step_id, tool, detail, error):
    return (f"<div class='feed-row{' err' if error else ''}'><span class='id'>{esc(step_id)}</span>"
            f"<span class='kind'>{TOOL_KIND.get(tool, '')}</span><span class='tool'>{esc(tool)}</span>"
            f"<span class='detail'>{esc(str(detail)[:140])}</span></div>")


def detail_of(arguments):
    args = arguments if isinstance(arguments, dict) else {}
    return args.get('query') or args.get('metric') or args.get('service') or args.get('trace_id') or args.get('backend') or ''


def show_diagnosis(output):
    report_path, metadata_path = output / 'diagnosis.json', output / 'metadata.json'
    metadata = json.loads(metadata_path.read_text()) if metadata_path.exists() else {}
    if not report_path.exists():
        st.error(f"No diagnosis was published: {metadata.get('error', 'see the investigation log above')}")
        return
    report = json.loads(report_path.read_text())
    usage = metadata.get('usage', [])
    kind = report['classification'] if report['classification'] in ('degraded', 'healthy') else ''
    answer = {'degraded': 'Yes', 'healthy': 'No'}.get(report['classification'], report['classification'].capitalize())
    cost = run_cost(metadata.get('model'), usage)
    stats = [f"{len(usage)} model turns", f"{metadata.get('tool_calls', 0)} queries",
             f"{round(metadata.get('elapsed_seconds') or 0)} s"] + ([f'${cost:.3f}'] if cost is not None else [])
    st.markdown(f"""<div class='card'>
      <div class='label' style='margin-bottom:10px'>Diagnosis by {esc(model_name(metadata.get('model')))}</div>
      <div class='verdict'>
      <div><div class='label'>Something wrong?</div><div class='value {kind}'>{esc(answer)}</div></div>
      <div><div class='label'>Cause located in</div><div class='value'>{esc(report.get('localized_service') or 'not established')}</div></div>
      <div><div class='label'>Confidence</div><div class='value'>{esc(report['confidence'])}</div></div></div>
      <div class='label' style='margin-top:16px'>Why</div>
      <div class='mechanism'>{esc_code(report['mechanism'])}</div>
      <div class='muted' style='font-size:.85rem; margin-top:8px'>{' · '.join(esc(x) for x in stats)}</div></div>""",
                unsafe_allow_html=True)
    with st.expander("Summary in the agent's words"):
        st.markdown(report['summary'])
    with st.expander(f"Evidence · {len(report['claims'])} cited claims"):
        for claim in report['claims']:
            st.markdown(f"- **{claim['kind']}** — {claim['text']}  `{', '.join(claim['query_ids'])}`")
    with st.expander('Alternatives and limitations'):
        for item in report.get('alternatives', []):
            st.markdown(f'- *Alternative:* {item}')
        for item in report.get('limitations', []):
            st.markdown(f'- *Limitation:* {item}')
    with st.expander('Technical details'):
        st.markdown(f"Model id `{metadata.get('model', '?')}` · input/output tokens "
                    f"{sum(u['input_tokens'] for u in usage):,} / {sum(u['output_tokens'] for u in usage):,}  \n"
                    f"Full audit of every query and result: `{output.relative_to(ROOT)}`")


def show_about(truth, problem, record=None, heading='About this incident'):
    """Plain-language card describing one experiment."""
    from runner import describe
    d = describe(truth)
    rows = [('Injected', f'<b>{esc(problem)}</b>. {esc(d["what"])}')]
    if d['size']:
        rows.append(('Strength', esc(d['size'])))
    if d['timing']:
        rows.append(('Timeline', esc(d['timing']) + (f" · {d['rps']:g} requests/s" if d['rps'] else '')))
    if d['why']:
        rows.append(('Why it is a test', esc(d['why'])))
    if d['answer']:
        rows.append(('A correct answer', esc(d['answer'])))
    if record:
        rows.append(('Track record', f'Agent correct in {record[0]} of {record[1]} evaluation runs'))
    body = ''.join(f'<dt>{k}</dt><dd>{v}</dd>' for k, v in rows)
    st.markdown(f"<div class='card'><h4>{esc(heading)}</h4><dl>{body}</dl></div>", unsafe_allow_html=True)


def show_comparison(case, truth, output, problem):
    """The injected cause, then what the agent and the two monitoring baselines concluded on the same case."""
    expected = truth.get('expected_diagnosis', {})
    fault = truth.get('expected_classification', 'healthy' if truth['scenario'] == 'healthy' else 'degraded') == 'degraded'
    show_about(truth, problem, heading='The injected cause')
    report_path = output / 'diagnosis.json'
    report = json.loads(report_path.read_text()) if report_path.exists() else {}
    monitors = baselines.diagnose(case)
    mark = lambda ok, text: f"<span class='{'ok' if ok else 'bad'}'>{'✓' if ok else '✗'} {text}</span>"
    rows = []
    if fault:
        agent_ok = localization(expected.get('component'), report.get('localized_service', ''))[0]
        agent_check = mark(agent_ok, 'service') + "<br><span style='opacity:.6'>cause: compare the text</span>"
    else:
        agent_check = mark(report.get('classification') == 'healthy', 'no false alarm')
    mechanism = report.get('mechanism') or '–'
    meta_path = output / 'metadata.json'
    agent_model = json.loads(meta_path.read_text()).get('model') if meta_path.exists() else None
    yes_no = lambda v: {'degraded': 'yes', 'healthy': 'no'}.get(v, v or 'no answer')
    rows.append(('agent', f'Agent · {model_name(agent_model)}', yes_no(report.get('classification')), report.get('localized_service') or '–',
                 mechanism[:220] + ('…' if len(mechanism) > 220 else ''), agent_check))
    for method, name in (('alerts', 'Alert rules'), ('correlation', 'Correlation ranking')):
        answer = monitors[method]
        if fault:
            check = (mark(localization(expected.get('component'), answer['localized_service'])[0], 'service') + '<br>' +
                     mark(answer['mechanism_family'] == mechanism_family(expected.get('mechanism')), 'cause'))
        else:
            check = mark(answer['classification'] == 'healthy', 'no false alarm')
        rows.append(('', name, yes_no(answer['classification']), answer['localized_service'] or '–',
                     answer['mechanism_family'].replace('_', ' '), check))
    body = ''.join(f"<tr class='{cls}'><td>{esc(n)}</td><td>{esc(v)}</td><td>{esc(b)}</td><td>{esc(c)}</td><td>{chk}</td></tr>"
                   for cls, n, v, b, c, chk in rows)
    st.markdown(f"<table class='cmp'><tr><th>Method</th><th>Something wrong?</th><th>Blamed</th><th>Cause it named</th><th>Check</th></tr>"
                f"{body}</table>", unsafe_allow_html=True)
    st.caption("In the evaluation the agent's cause is graded by an LLM judge. Monitoring baselines are fixed rules "
               'over the same window and answer instantly.')


st.set_page_config(page_title='RCA Agent Demo', layout='wide')
st.markdown(CSS, unsafe_allow_html=True)
st.markdown("""<div class='hero'><h1>Root-cause analysis agent</h1>
<p>Give the agent a one-line symptom and a time window. It investigates metrics, logs and traces on its own,
read-only, and reports a cause backed by cited evidence.</p>
<div class='sources'>Prometheus · Loki · Jaeger · hotel-booking microservices</div></div>""",
            unsafe_allow_html=True)

with st.sidebar:
    st.markdown('#### Advanced settings')
    effort = st.selectbox('Reasoning effort', ['medium', 'low', 'high', 'auto'],
                          help='OpenAI models only; open models run without a reasoning setting. The evaluation used medium.')
    max_turns = st.slider('Max model turns', 2, 12, 12)
    st.divider()
    blind = st.toggle('Blind mode: hide fault names', value=False,
                      help='Lists cases without revealing the injected fault, so the audience can guess before the reveal.')

st.markdown("<div class='step'>Step 1 · Choose an incident</div>", unsafe_allow_html=True)
mode = st.radio('Input', ['Recorded incident', 'Saved run (instant replay)', 'Custom symptom (live)'],
                horizontal=True, label_visibility='collapsed')
truth, selected = None, None

if mode == 'Saved run (instant replay)':
    from dashboard import replay
    saved = sorted((d for d in DEMO_RUNS.glob('*/diagnosis') if (d / 'diagnosis.json').exists()),
                   key=lambda d: d.stat().st_mtime, reverse=True)
    if not saved:
        st.warning('No saved demo runs yet: run one investigation first.')
        st.stop()

    def saved_label(i):
        from runner import problem_name
        when = datetime.datetime.fromtimestamp(saved[i].stat().st_mtime).strftime('%d %b %H:%M')
        meta = saved[i] / 'metadata.json'
        model_id = json.loads(meta.read_text()).get('model') if meta.exists() else None
        case_file = saved[i].parent / 'case.txt'
        problem = 'Custom symptom'
        if case_file.exists():
            truth_path = Path(case_file.read_text().strip()) / 'control/ground_truth.json'
            if truth_path.exists():
                problem = problem_name(json.loads(truth_path.read_text())) if not blind else 'Recorded incident'
        return f"{problem} · investigated by {model_name(model_id)} · {when}"
    pick = saved[st.selectbox('Saved investigation', range(len(saved)), format_func=saved_label)]
    prompt, steps = replay(pick)
    import re
    found = re.search(r'Reported symptom:\s*(.*?)\s*Observation window', prompt, re.S) or \
        re.search(r'\n\n(.*?)\n\n', prompt, re.S)
    st.markdown(f"<div class='symptom'>“{esc_code(found.group(1) if found else prompt)}”</div>", unsafe_allow_html=True)
    st.markdown("<div class='step'>Step 2 · Investigation</div>", unsafe_allow_html=True)
    with st.expander(f'{len(steps)} queries, in order', expanded=False):
        rows = []
        for step in steps:
            try:
                args = json.loads(step['arguments'])
            except ValueError:
                args = {}
            rows.append(feed_row(step['query_id'] or '', step['tool'], detail_of(args), step['status'] == 'error'))
        st.markdown(f"<div class='feed'>{''.join(rows)}</div>", unsafe_allow_html=True)
    st.markdown("<div class='step'>Step 3 · Diagnosis</div>", unsafe_allow_html=True)
    show_diagnosis(pick)
    case_file = pick.parent / 'case.txt'
    if case_file.exists():
        case = Path(case_file.read_text().strip())
        truth = json.loads((case / 'control/ground_truth.json').read_text())
        from runner import problem_name
        st.markdown("<div class='step'>Step 4 · Reveal</div>", unsafe_allow_html=True)
        with st.expander('Reveal the injected cause and compare with monitoring'):
            show_comparison(case, truth, pick, problem_name(truth))
    st.stop()

if mode == 'Recorded incident':
    cases = recorded_cases()
    if not cases:
        st.warning('No usable recorded cases found under experiments/artifacts/ (heldout-v*/ or demo-cases/).')
        st.stop()

    def label(i):
        c = cases[i]
        when = c['ended'].strftime('%d %b %H:%M') if c['ended'] else 'unknown time'
        expired = 'Expired · ' if not c['fresh'] else ''
        if blind:
            return f"{expired}Incident {i + 1} · {c['collection']} · recorded {when} UTC"
        healthy = c['truth'].get('expected_classification') == 'healthy' or c['truth'].get('scenario') == 'healthy'
        details = c['timing'] if healthy or c['collection'] == 'Demo recording' else f"{c['strength']}, {c['timing']}"
        score = f" · agent {c['record'][0]}/{c['record'][1]} in evaluation" if c['record'] else ''
        return f"{expired}{c['problem']} ({details}) · {c['collection']} · {when}{score}"
    selected = cases[st.selectbox('Incident', range(len(cases)), format_func=label)]
    if not selected['fresh']:
        st.error('This window is older than 7 days: Jaeger and Loki have deleted its traces and logs, so a live '
                 'investigation will fail or mislead. Pick a fresh case, or record new ones with demo/prepare_cases.sh.')
    start = datetime.datetime.fromisoformat(selected['incident']['start_utc'])
    ended = selected['ended'].strftime('%H:%M') if selected['ended'] else '?'
    st.markdown(f"<div class='symptom'>“{esc_code(selected['incident']['symptom'])}”"
                f"<div class='meta'>Observation window "
                f"{start.strftime('%d %b %Y, %H:%M')}–{ended} UTC · the only other thing the agent is told</div></div>",
                unsafe_allow_html=True)
    target, truth = selected['case'], selected['truth']
    if blind:
        st.caption('Blind mode: the injected fault is explained after the investigation.')
    else:
        show_about(truth, selected['problem'], selected['record'])
else:
    symptom = st.text_area('Reported symptom', 'Requests to `/hotels` appeared slower than earlier requests.')
    minutes = st.slider('Observation window: the last N minutes', 3, 30, 10)
    target = None
    seen = live_requests(minutes)
    if seen is None:
        st.warning('Could not reach Prometheus to check traffic. The testbed must be running.')
    elif seen < 100 * minutes:
        st.error(f'Only about {seen} /hotels requests in the last {minutes} minutes. The app is idle, so there is nothing '
                 'to investigate: the agent will correctly answer "inconclusive". Start an experiment first, e.g. '
                 '`.venv/bin/python -B experiments/run.py run --scenario search-duplicate-rates --split-override demo '
                 '--output experiments/artifacts/demo-cases`, and investigate once its fault phase has run for a minute or two.')
        if not st.checkbox('Run anyway'):
            st.stop()
    else:
        st.caption(f'About {seen:,} /hotels requests in this window.')

st.markdown("<div class='step'>Step 2 · Investigate</div>", unsafe_allow_html=True)
pick_model, note = st.columns([2, 3])
model = pick_model.selectbox('Model', list(MODELS), format_func=lambda m: f'{MODELS[m][0]} — {MODELS[m][1]}')
name, role, key_name = MODELS[model]
price = prices().get(model)
details = []
if price and price.get('input') is not None:
    estimate = (PER_RUN_TOKENS[0] * price['input'] + PER_RUN_TOKENS[1] * price['output']) / 1e6
    details.append(f'about ${estimate:.2f} per investigation')
details.append('the model behind the main result' if model == 'gpt-6-luna' else 'comparison model; the main results use GPT-6 Luna')
note.markdown(f"<div class='muted' style='padding-top:34px; font-size:.9rem'>{esc(' · '.join(details).capitalize())}</div>",
              unsafe_allow_html=True)
if key_name and not os.environ.get(key_name):
    from agent import load_environment
    load_environment()
    if not os.environ.get(key_name):
        st.error(f'Set {key_name} in the repository .env to use this model.')
if st.button(f'Investigate with {name}', type='primary', use_container_width=True):
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    run_dir = DEMO_RUNS / stamp
    if target is None:
        end = datetime.datetime.now(datetime.timezone.utc)
        incident = {'symptom': symptom, 'start_utc': (end - datetime.timedelta(minutes=minutes)).isoformat(),
                    'end_utc': end.isoformat()}
        (run_dir / 'agent_input').mkdir(parents=True)
        target = run_dir / 'agent_input/incident.json'
        target.write_text(json.dumps(incident, indent=2) + '\n')
    output = run_dir / 'diagnosis'
    run_dir.mkdir(parents=True, exist_ok=True)
    if truth:
        (run_dir / 'case.txt').write_text(str(target) + '\n')
    progress = st.progress(0.0, text='Starting investigation…')
    with st.status(f'{name} is investigating…', expanded=True) as status:
        feed, rows = st.empty(), []

        def log(event):
            if event['type'] == 'turn':
                progress.progress(min(event['turn'] / event['total'], 1.0), text=f"Model turn {event['turn']} of {event['total']}")
            elif event['type'] == 'query':
                rows.append(feed_row(event['id'], event['tool'], detail_of(event['arguments']), event['status'] == 'error'))
                feed.markdown(f"<div class='feed'>{''.join(rows)}</div>", unsafe_allow_html=True)
        code = run_agent(target, output, model, max_turns, effort, log)
        status.update(label=f'Investigation finished · {len(rows)} queries' if code == 0 else 'Investigation failed',
                      state='complete' if code == 0 else 'error', expanded=False)
    progress.empty()
    st.markdown("<div class='step'>Step 3 · Diagnosis</div>", unsafe_allow_html=True)
    show_diagnosis(output)
    if truth:
        st.markdown("<div class='step'>Step 4 · Reveal</div>", unsafe_allow_html=True)
        with st.expander('Reveal the injected cause and compare with monitoring'):
            show_comparison(target, truth, output, selected['problem'])
