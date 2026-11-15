"""Helpers for the demo app: find recorded cases, run the unchanged agent, parse its progress."""

import json
from pathlib import Path
import subprocess

ROOT = Path(__file__).resolve().parents[1]
ARTIFACTS = ROOT / 'experiments/artifacts'
DEMO_RUNS = ARTIFACTS / 'demo'
PYTHON = ROOT / '.venv/bin/python'


def recorded_cases():
    """Usable recorded cases: validation passed and not superseded by an audit."""
    cases = []
    for incident in sorted(ARTIFACTS.glob('*-v1/**/agent_input/incident.json')):
        case = incident.parents[1]
        truth_path, audit_path = case / 'control/ground_truth.json', case / 'control/validation-audit.json'
        if not truth_path.exists():
            continue
        truth = json.loads(truth_path.read_text())
        audit = json.loads(audit_path.read_text()) if audit_path.exists() else {}
        if not truth.get('validation', {}).get('passed') or audit.get('passed') is False:
            continue
        cases.append({'case': case, 'incident': json.loads(incident.read_text()), 'truth': truth})
    return cases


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
