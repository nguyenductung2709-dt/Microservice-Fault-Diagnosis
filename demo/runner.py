"""Helpers for the demo app: find recorded cases, run the unchanged agent, parse its progress."""

import datetime
import json
from pathlib import Path
import subprocess

ROOT = Path(__file__).resolve().parents[1]
ARTIFACTS = ROOT / 'experiments/artifacts'
DEMO_RUNS = ARTIFACTS / 'demo'
PYTHON = ROOT / '.venv/bin/python'


# Jaeger and Loki keep 7 days; an older case can no longer be investigated live.
RETENTION = datetime.timedelta(days=7)
SOURCES = ('demo-cases/**/agent_input/incident.json', 'heldout-v*/**/agent_input/incident.json')

# Plain-language fault names, matching the results dashboard.
PROBLEMS = {'database_latency': 'Slow database connection', 'dependency_latency': 'Slow cache connection',
            'cache_churn': 'Cache keeps being cleared', 'cpu_throttling': 'CPU limit',
            'extra_computation': 'Slow code, new family', 'call_amplification': 'Duplicate calls',
            'lock_contention': 'Waiting on a lock', 'no_user_impact': 'Unrelated CPU spike',
            'workload_composition': 'Traffic mix changed'}


# What each experiment does and why it is a meaningful test, in plain language.
EXPLANATIONS = {
    'database_latency': ('Extra network delay is added between the profile service and its MongoDB database.',
                         'The slowdown sits behind the profile service, so the agent must look past the service to its database '
                         'and rule out a cache problem, which looks similar from outside.'),
    'dependency_latency': ('Extra network delay is added between the rate service and its memcached cache. The cache still '
                           'answers every lookup and the number of calls does not change; each call is just slower.',
                           'Rate, search and the cache all look slower together; the agent must find which hop added the time.'),
    'cache_churn': ('A background process keeps deleting cache entries, so lookups miss the cache and read from the database.',
                    'No single call becomes much slower. The signal is extra database work per request, which a simple '
                    'latency alert does not name.'),
    'cpu_throttling': ('The frontend container is given a very small CPU budget. When it uses the budget up, the kernel pauses it.',
                       'Only some requests slow down, so averages barely move. The agent must connect a rise in the tail '
                       'to CPU throttling in the frontend.'),
    'extra_computation': ('The geo service spends extra CPU on every lookup, like an inefficient code path shipped in a deploy. '
                          'It has no CPU limit, so nothing is throttled, and its callers and dependencies are unchanged.',
                          'This fault family was invented after the agent was frozen, so the agent has never seen anything like it.'),
    'call_amplification': ('The search service calls the rate service several times per request instead of once, like '
                           'duplicated retries. Each call stays fast; there are simply more of them.',
                           'No service is slow per call and nothing errors. Monitoring sees more traffic to rate, not why. '
                           'The agent must count calls per request in traces.'),
    'lock_contention': ('Reservation requests queue on a slow critical section inside the service. Its CPU and its database '
                        'and cache calls stay normal.',
                        'The service gets slower while every resource looks healthy. The agent must conclude that requests are '
                        'waiting inside the service, after ruling out CPU and dependencies.'),
    'healthy': ('Nothing is changed. The symptom report is the same kind as for real faults.',
                'The correct answer is that no incident is supported. It tests whether the agent invents a problem.'),
    'no_user_impact': ('The review service is CPU-throttled, but no user-facing route calls it.',
                       'A loud, real-looking signal with no effect on users. The correct answer is no user-facing incident.'),
    'workload_composition': ('The mix of requests changes, so average latency shifts, but each route behaves as before.',
                             'An average can move without anything breaking. The agent must compare routes separately.'),
}


def fault_size(truth):
    """One plain line about how strong the injected change was, from the recorded parameters."""
    params, mechanism = truth.get('params') or {}, truth.get('expected_diagnosis', {}).get('mechanism')
    if 'delay_ms' in params:
        return f"+{params['delay_ms']} ms of network delay per call"
    if 'cpu_quota' in params:
        return f"CPU budget of {params['cpu_quota'] / 100000:g} cores"
    value = params.get('value')
    if value is not None:
        return {'call_amplification': f'{value:g} rate calls per search instead of 1',
                'lock_contention': f'each critical section held {value:g} ms longer',
                'extra_computation': f'{value:g} ms of extra CPU work per lookup'}.get(mechanism, f'strength {value:g}')
    if mechanism == 'cache_churn':
        return 'cache keys deleted continuously during the incident'
    return None


def describe(truth):
    """Plain-language explanation of one recorded experiment."""
    mechanism = truth.get('expected_diagnosis', {}).get('mechanism') or ('healthy' if truth.get('scenario') == 'healthy' else '')
    what, why = EXPLANATIONS.get(mechanism, (truth.get('title', ''), ''))
    if truth.get('decoy') and mechanism != 'no_user_impact':
        what += ' At the same time, the unrelated review service is CPU-throttled to mislead.'
    phases = truth.get('phases') or {}
    seconds = {name: round((phase['end_unix_ns'] - phase['start_unix_ns']) / 1e9)
               for name, phase in phases.items() if 'end_unix_ns' in phase and 'start_unix_ns' in phase}
    fault = truth.get('expected_classification', 'healthy' if truth.get('scenario') == 'healthy' else 'degraded') == 'degraded'
    middle = 'with the fault active' if fault else 'in the observed window'
    timing = (f"{seconds.get('baseline', '?')} s normal, then {seconds.get('incident', '?')} s {middle}, "
              f"then {seconds.get('recovery', '?')} s recovery") if seconds else None
    expected = truth.get('expected_diagnosis', {})
    return {'what': what, 'why': why, 'size': fault_size(truth), 'timing': timing,
            'answer': expected.get('conclusion', ''), 'evidence': expected.get('evidence_to_check', []),
            'rps': (truth.get('workload') or {}).get('rps')}


def problem_name(truth):
    mechanism = truth.get('expected_diagnosis', {}).get('mechanism')
    name = PROBLEMS.get(mechanism) or ('Nothing wrong' if truth.get('scenario') == 'healthy' else truth.get('scenario', '?'))
    return name + (' + misleading CPU spike' if truth.get('decoy') and mechanism != 'no_user_impact' else '')


def collection_label(case, truth):
    if 'demo-cases' in case.parts:
        return 'Demo recording'
    split = truth.get('split', '')
    return f"Collection {split[len('test-v'):] if split.startswith('test-v') else 1}" if split.startswith('test') else split or '?'


def evaluation_record(path=ARTIFACTS / 'evaluations/test-set/summary.json'):
    """Agent results per case from the saved test-set evaluation: {case name: (correct, runs)}."""
    try:
        rows = json.loads(Path(path).read_text())['runs']
    except (OSError, ValueError, KeyError):
        return {}
    record = {}
    for row in rows:
        if row.get('mode') != 'structured':
            continue
        fault = row.get('expected_classification') == 'degraded'
        ok = bool(row.get('mechanism_effective')) if fault else bool(row.get('incident_correct'))
        correct, runs = record.get(Path(row['case']).name, (0, 0))
        record[Path(row['case']).name] = (correct + ok, runs + 1)
    return record


def recorded_cases(now=None):
    """Usable recorded cases, freshest first: validation passed and not superseded by an audit."""
    now = now or datetime.datetime.now(datetime.timezone.utc)
    record = evaluation_record()
    cases = []
    for incident in sorted({path for pattern in SOURCES for path in ARTIFACTS.glob(pattern)}):
        case = incident.parents[1]
        truth_path, audit_path = case / 'control/ground_truth.json', case / 'control/validation-audit.json'
        if not truth_path.exists():
            continue
        truth = json.loads(truth_path.read_text())
        audit = json.loads(audit_path.read_text()) if audit_path.exists() else {}
        if not truth.get('validation', {}).get('passed') or audit.get('passed') is False:
            continue
        details = json.loads(incident.read_text())
        try:
            ended = datetime.datetime.fromisoformat(details['end_utc'])
        except (KeyError, ValueError):
            ended = None
        cases.append({'case': case, 'incident': details, 'truth': truth, 'ended': ended,
                      'fresh': ended is not None and now - ended < RETENTION,
                      'problem': problem_name(truth), 'collection': collection_label(case, truth),
                      'strength': 'mild' if truth.get('scenario', '').endswith('-mild') else 'full strength',
                      'timing': 'shifted timing' if 'shifted' in case.parts else 'standard timing',
                      'record': record.get(case.name)})
    epoch = datetime.datetime.min.replace(tzinfo=datetime.timezone.utc)
    # Demo recordings first, then usable cases grouped by problem, expired windows last.
    return sorted(cases, key=lambda c: (c['collection'] != 'Demo recording', not c['fresh'], c['problem'],
                                        -(c['ended'] or epoch).timestamp()))


def parse_progress(line):
    """Turn the agent's --verbose stderr lines into display events."""
    if line.startswith('Investigation '):
        done, total = line.split()[1].split('/')
        return {'type': 'turn', 'turn': int(done), 'total': int(total)}
    if line.startswith('query:'):
        query_id, tool, rest = (line.split(' ', 2) + ['', ''])[:3]
        try:
            arguments, end = json.JSONDecoder().raw_decode(rest)
            result = json.loads(rest[end:].strip() or '{}')
        except ValueError:
            arguments, result = rest[:200], {}
        return {'type': 'query', 'id': query_id, 'tool': tool, 'arguments': arguments,
                'status': result.get('status'), 'error': result.get('error')}
    return None


def run_agent(case_or_incident, output, model, max_turns, effort, log):
    command = [str(PYTHON), '-B', str(ROOT / 'agent/agent.py'), str(case_or_incident), '--output', str(output),
               '--max-turns', str(max_turns), '--reasoning-effort', effort, '--verbose']
    if model:
        command += ['--model', model]
    process = subprocess.Popen(command, cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
    for line in process.stdout:
        event = parse_progress(line.rstrip('\n'))
        if event:
            log(event)
        elif line.strip() and not line.startswith(str(output)):
            log({'type': 'text', 'text': line.strip()[:400]})
    return process.wait()
