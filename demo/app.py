"""Interactive demo: give the RCA agent a symptom and time window, watch it investigate, read its diagnosis.

Run from the repository root (the testbed must be running and retain the chosen window):

    .venv/bin/python -m streamlit run demo/app.py

The app launches the unchanged agent (agent/agent.py) as a subprocess, exactly as evaluations do.
Recorded cases reveal their injected cause only after the run, for comparison.
"""

import datetime
import json
import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))

import streamlit as st

from runner import DEMO_RUNS, ROOT, recorded_cases, run_agent


def show_diagnosis(output):
    report_path, metadata_path = output / 'diagnosis.json', output / 'metadata.json'
    metadata = json.loads(metadata_path.read_text()) if metadata_path.exists() else {}
    if not report_path.exists():
        st.error(f"No diagnosis was published: {metadata.get('error', 'see the log above')}")
        return
    report = json.loads(report_path.read_text())
    labels = {'degraded': ('Degraded', '🔴'), 'healthy': ('Healthy', '🟢'), 'inconclusive': ('Inconclusive', '🟡')}
    name, icon = labels.get(report['classification'], (report['classification'], ''))
    usage = metadata.get('usage', [])
    a, b, c, d = st.columns(4)
    a.metric('Classification', f'{icon} {name}')
    b.metric('Confidence', report['confidence'])
    c.metric('Model turns', len(usage))
    d.metric('Tokens in / out', f"{sum(u['input_tokens'] for u in usage):,} / {sum(u['output_tokens'] for u in usage):,}")
    st.markdown(f"**Localized:** {report.get('localized_service') or 'not established'}")
    st.markdown(f"**Summary.** {report['summary']}")
    st.markdown(f"**Mechanism.** {report['mechanism']}")
    with st.expander(f"Evidence ({len(report['claims'])} cited claims)", expanded=True):
        for claim in report['claims']:
            st.markdown(f"- *{claim['kind']}*: {claim['text']} `{', '.join(claim['query_ids'])}`")
    with st.expander('Alternatives and limitations'):
        for item in report.get('alternatives', []):
            st.markdown(f'- Alternative: {item}')
        for item in report.get('limitations', []):
            st.markdown(f'- Limitation: {item}')
    st.caption(f'Full audit (every query and result): {output.relative_to(ROOT)}')


st.set_page_config(page_title='RCA Agent Demo', page_icon='🔎', layout='wide')
st.title('Root-cause analysis agent')
st.caption('Give the agent a reported symptom and an observation window. It queries Prometheus, Loki and Jaeger '
           'read-only, then reports a cited diagnosis. The agent is the frozen evaluated version.')

with st.sidebar:
    st.header('Settings')
    model = st.text_input('Model', value=os.getenv('OPENAI_DEFAULT_MODEL', 'gpt-6-luna'))
    max_turns = st.slider('Max model turns', 2, 12, 12)
    effort = st.selectbox('Reasoning effort', ['medium', 'low', 'high', 'auto'])
    st.caption('Each run calls the OpenAI API (typically 100k–200k input tokens).')

mode = st.radio('Input', ['Recorded incident', 'Custom symptom (live testbed)'], horizontal=True)
truth = None
if mode == 'Recorded incident':
    cases = recorded_cases()
    if not cases:
        st.warning('No usable recorded cases found under experiments/artifacts/*-v1.')
        st.stop()
    labels = [f"{c['truth'].get('split', '?')} · {c['case'].name[:16]} · {c['incident']['symptom'][:90]}" for c in cases]
    choice = st.selectbox('Incident', range(len(cases)), format_func=lambda i: labels[i])
    selected = cases[choice]
    st.text_area('Symptom the agent receives', selected['incident']['symptom'], disabled=True)
    st.caption(f"Window: {selected['incident']['start_utc']} → {selected['incident']['end_utc']}")
    target, truth = selected['case'], selected['truth']
else:
    symptom = st.text_area('Reported symptom', 'Requests to `/hotels` appeared slower than earlier requests.')
    minutes = st.slider('Observation window: the last N minutes', 3, 30, 10)
    st.caption('The testbed must be running with traffic in this window, e.g. while '
               '`python3 -B experiments/run.py run --scenario <name>` is collecting a case.')
    target = None

if st.button('Investigate', type='primary'):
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
    progress = st.progress(0.0, text='Starting investigation…')
    with st.status('Investigating…', expanded=True) as status:
        def log(event):
            if event['type'] == 'turn':
                progress.progress(min(event['turn'] / event['total'], 1.0), text=f"Model turn {event['turn']} of {event['total']}")
            elif event['type'] == 'query':
                args = event['arguments'] if isinstance(event['arguments'], dict) else {}
                detail = args.get('query') or args.get('metric') or args.get('service') or args.get('trace_id') or ''
                mark = '❌' if event['status'] == 'error' else '✅'
                st.markdown(f"{mark} `{event['id']}` **{event['tool']}** {('· `' + str(detail)[:120] + '`') if detail else ''}")
            elif event['type'] == 'text' and not event['text'].startswith('{'):
                st.caption(event['text'])
        code = run_agent(target, output, model, max_turns, effort, log)
        status.update(label='Investigation finished' if code == 0 else 'Investigation failed', state='complete' if code == 0 else 'error')
    progress.empty()
    st.subheader('Diagnosis')
    show_diagnosis(output)
    if truth:
        with st.expander('Reveal the injected cause (ground truth)'):
            expected = truth.get('expected_diagnosis', {})
            st.markdown(f"**Scenario:** {truth['scenario']}  \n**Expected:** {truth.get('expected_classification', 'degraded')} · "
                        f"{expected.get('component', 'no component')} · {expected.get('mechanism', '')}  \n{expected.get('conclusion', '')}")
