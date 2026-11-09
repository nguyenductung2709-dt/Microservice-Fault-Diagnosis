#!/usr/bin/env python3
"""Repeat blind agent investigations and summarize machine checks plus explicit reviewer assessment."""

import argparse
import contextlib
import tempfile
from concurrent.futures import ThreadPoolExecutor
import datetime
import gzip
import hashlib
import json
import os
from pathlib import Path
import random
import subprocess
import sys

from agent import DEFAULT_MODEL, DEFAULT_MAX_TURNS, DEFAULT_REASONING_EFFORT, load_environment, source_snapshot


ROOT = Path(__file__).resolve().parents[1]


def score(run, review=None):
    output = Path(run['output'])
    metadata = json.loads((output / 'metadata.json').read_text()) if (output / 'metadata.json').exists() else {}
    report = json.loads((output / 'diagnosis.json').read_text()) if (output / 'diagnosis.json').exists() else None
    # Only the evaluator reads private control data, after the subprocess exits.
    truth = json.loads((Path(run['case']) / 'control/ground_truth.json').read_text())
    # A later dataset audit can disqualify a case without rewriting the
    # original telemetry, validation result, label, or model reports.
    audit_path = Path(run['case']) / 'control/validation-audit.json'
    validation_audit = json.loads(audit_path.read_text()) if audit_path.exists() else None
    if validation_audit is not None and type(validation_audit.get('passed')) is not bool:
        raise ValueError('Validation audit must declare passed as true or false')
    original_validation = truth.get('validation', {}).get('passed')
    expected = truth.get('expected_classification', 'healthy' if truth['scenario'] == 'healthy' else 'degraded')
    supplied = (review or {}).get(run['id'], {})
    mechanism = supplied.get('mechanism_correct')
    localization = supplied.get('localization_correct')
    unsupported = supplied.get('unsupported_claim_indices')
    if mechanism is not None and type(mechanism) is not bool:
        raise ValueError('mechanism_correct must be true, false, or null pending review')
    if localization is not None and type(localization) is not bool:
        raise ValueError('localization_correct must be true, false, or null pending review')
    if unsupported is not None:
        if not isinstance(unsupported, list) or any(type(i) is not int or not report or not 0 <= i < len(report['claims']) for i in unsupported):
            raise ValueError('unsupported_claim_indices must contain valid zero-based claim indices, or null pending review')
    checkpoints = json.loads((output / 'checkpoints.json').read_text()) if (output / 'checkpoints.json').exists() else []
    return {**run, 'scenario': truth['scenario'],
            'experiment_validation_passed': False if validation_audit and not validation_audit['passed'] else original_validation,
            'original_validation_passed': original_validation, 'validation_audit': validation_audit,
            'numerical_claims_checked': sum(c.get('count', 0) for c in checkpoints if c['action'] == 'declared_comparisons_checked'),
            'source_sha256': metadata.get('source_sha256'),
            'model': metadata.get('model'), 'reasoning_effort': metadata.get('reasoning_effort'),
            'source_matches_frozen': metadata.get('source_sha256') == run['expected_source_sha256'] if run.get('expected_source_sha256') else None,
            'measurement_retries': sum(c['action'] in ('request_measurement', 'request_claim_evidence') for c in checkpoints), 'status': metadata.get('status', 'failed'), 'expected_classification': expected,
            'classification': report['classification'] if report else None,
            'incident_correct': report['classification'] == expected if report else False,
            'mechanism_correct': mechanism, 'localization_correct': localization,
            'localized_service': report.get('localized_service', '') if report else '',
            'mechanism': report.get('mechanism', '') if report else None,
            'unsupported_claim_indices': unsupported,
            'review_notes': supplied.get('notes', ''),
            'model_turns': len(metadata.get('usage', [])), 'tool_calls': metadata.get('tool_calls', 0),
            'backend_queries': metadata.get('backend_queries', 0), 'reused_queries': metadata.get('reused_queries', 0),
            'tool_errors': sum(q['status'] == 'error' for q in metadata.get('queries', {}).values()),
            'input_tokens': sum(u['input_tokens'] for u in metadata.get('usage', [])),
            'output_tokens': sum(u['output_tokens'] for u in metadata.get('usage', [])),
            'elapsed_seconds': metadata.get('elapsed_seconds'), 'error': metadata.get('error')}


def summarize(folder):
    runs = json.loads((folder / 'runs.json').read_text())
    review_path = folder / 'review.json'
    review = json.loads(review_path.read_text()) if review_path.exists() else {}
    rows = [score(run, review) for run in runs]
    groups = {}
    for mode in sorted({r['mode'] for r in rows}):
        subset = [r for r in rows if r['mode'] == mode]
        eligible = [r for r in subset if r['experiment_validation_passed'] is not False]
        checked = [r for r in eligible if r['mechanism_correct'] is not None]
        located = [r for r in eligible if r['localization_correct'] is not None]
        faults = [r for r in eligible if r['expected_classification'] == 'degraded']
        fault_checked = [r for r in faults if r['mechanism_correct'] is not None]
        audited = [r for r in eligible if r['unsupported_claim_indices'] is not None]
        groups[mode] = dict(runs=len(subset), completed=sum(r['status'] == 'completed' for r in subset),
                            source_mismatches=sum(r['source_matches_frozen'] is False for r in subset),
                            valid_experiments=len(eligible), incident_correct=sum(r['incident_correct'] for r in eligible),
                            localization_reviewed=len(located), localization_correct=sum(r['localization_correct'] for r in located),
                            fault_runs=len(faults), fault_mechanism_reviewed=len(fault_checked),
                            fault_mechanism_correct=sum(r['mechanism_correct'] for r in fault_checked),
                            mechanism_reviewed=len(checked), mechanism_correct=sum(r['mechanism_correct'] for r in checked),
                            claims_reviewed_runs=len(audited), unsupported_claims=sum(len(r['unsupported_claim_indices']) for r in audited),
                            tool_errors=sum(r['tool_errors'] for r in subset),
                            input_tokens=sum(r['input_tokens'] for r in subset), output_tokens=sum(r['output_tokens'] for r in subset))
    result = {'method': 'Blind model subprocesses. Automatic incident classification and completion checks. Mechanisms and unsupported claims require explicit reviewer assessment; null is pending, never a pass. Historical-window repeats assess run variability, not generalization to new faults.',
              'groups': groups, 'runs': rows}
    (folder / 'summary.json').write_text(json.dumps(result, indent=2) + '\n')
    print(json.dumps(groups, indent=2))


def baseline_agent(ref, folder):
    commit = subprocess.check_output(['git', 'rev-parse', '--verify', ref + '^{commit}'], cwd=ROOT, text=True).strip()
    paths = subprocess.check_output(['git', 'ls-tree', '-r', '--name-only', commit, '--', 'agent'], cwd=ROOT, text=True).splitlines()
    files = {}
    for name in paths:
        path = Path(name)
        if path.parent != Path('agent') or path.name.startswith('test_') or path.suffix not in ('.py', '.txt'):
            continue
        content = subprocess.check_output(['git', 'show', f'{commit}:{name}'], cwd=ROOT)
        target = folder / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
        files[name] = content.decode()
    if not (folder / 'agent/agent.py').is_file():
        raise ValueError('Baseline commit has no agent/agent.py')
    return commit, files


def snapshot_agent(path, folder):
    with gzip.open(path, 'rt', encoding='utf-8') as handle:
        snapshot = json.load(handle)
    files = snapshot['files']
    digest = hashlib.sha256(json.dumps(files, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    if digest != snapshot.get('sha256') or 'agent.py' not in files:
        raise ValueError('Baseline snapshot must contain agent.py and match its source SHA256')
    for name, content in files.items():
        candidate = Path(name)
        if (candidate.name != name or candidate.suffix not in ('.py', '.txt')
                or name.startswith('test_') or not isinstance(content, str)):
            raise ValueError('Baseline snapshot may contain only flat Python source and requirements files')
    for name, content in files.items():
        target = folder / 'agent' / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)
    return digest, {'agent/' + name: content for name, content in files.items()}


def run_cases(args):
    args.output.mkdir(parents=True, exist_ok=False)
    frozen = source_snapshot()
    with gzip.open(args.output / 'frozen-agent.json.gz', 'wt', encoding='utf-8') as handle:
        json.dump(frozen, handle)
    with contextlib.ExitStack() as lifetime:
        baseline_path, baseline_ref, baseline_sha = None, None, None
        if args.baseline_ref or args.baseline_snapshot:
            baseline_path = Path(lifetime.enter_context(tempfile.TemporaryDirectory(prefix='rca-baseline-')))
            if args.baseline_snapshot:
                baseline_sha, files = snapshot_agent(args.baseline_snapshot, baseline_path)
                baseline_ref = 'snapshot:' + baseline_sha
            else:
                baseline_ref, files = baseline_agent(args.baseline_ref, baseline_path)
            with gzip.open(args.output / 'baseline-agent.json.gz', 'wt', encoding='utf-8') as handle:
                json.dump({'revision': baseline_ref, 'source_sha256': baseline_sha, 'files': files}, handle)
        modes = ['structured'] + (['native'] if args.compare_native else []) + (['baseline'] if baseline_path else [])
        jobs = [dict(expected_source_sha256=baseline_sha if mode == 'baseline' else frozen['sha256'],
                     baseline_ref=baseline_ref if mode == 'baseline' else None,
                     id=f'{mode}-{case.name}-{repeat + 1}', case=str(case.resolve()), mode=mode,
                     output=str((args.output / f'{mode}-{case.name}-{repeat + 1}').resolve()))
                for mode in modes for case in args.cases for repeat in range(args.repeat)]
        if len({job['id'] for job in jobs}) != len(jobs):
            raise ValueError('Case directory names must be distinct')
        random.Random(args.seed).shuffle(jobs)
        (args.output / 'runs.json').write_text(json.dumps(jobs, indent=2) + '\n')
        def execute(job):
            script = baseline_path / 'agent/agent.py' if job['mode'] == 'baseline' else ROOT / 'agent/agent.py'
            command = [sys.executable, '-B', str(script), job['case'], '--model', args.model,
                       '--max-turns', str(args.max_turns), '--reasoning-effort', args.reasoning_effort, '--output', job['output']]
            if job['mode'] == 'native':
                command.append('--native-queries')
            with (args.output / (job['id'] + '.log')).open('w') as log:
                result = subprocess.run(command, stdout=log, stderr=log, cwd=ROOT)
            print(job['id'], 'completed' if result.returncode == 0 else 'failed', flush=True)
        with ThreadPoolExecutor(max_workers=args.workers) as pool:
            list(pool.map(execute, jobs))
    # Private labels are read only after every agent subprocess has finished.
    reviews = {}
    for job in jobs:
        truth = json.loads((Path(job['case']) / 'control/ground_truth.json').read_text())
        report_path = Path(job['output']) / 'diagnosis.json'
        report = json.loads(report_path.read_text()) if report_path.exists() else {}
        reviews[job['id']] = dict(localization_correct=None, mechanism_correct=None, unsupported_claim_indices=None, notes='',
                                  expected=truth.get('expected_diagnosis'), claims=report.get('claims', []))
    (args.output / 'review.json').write_text(json.dumps(reviews, indent=2) + '\n')
    summarize(args.output)


def main():
    load_environment()
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    run = sub.add_parser('run')
    run.add_argument('cases', type=Path, nargs='+')
    run.add_argument('--repeat', type=int, default=2)
    baseline = run.add_mutually_exclusive_group()
    baseline.add_argument('--baseline-ref', help='Run a committed agent from an isolated temporary copy with the same model/budget')
    baseline.add_argument('--baseline-snapshot', type=Path, help='Replay a saved frozen-agent.json.gz with source hash verification')
    run.add_argument('--compare-native', action='store_true', help='Ablate structured aggregations; schema tools, report validation and budget are retained')
    run.add_argument('--model', default=os.getenv('OPENAI_DEFAULT_MODEL', DEFAULT_MODEL))
    run.add_argument('--max-turns', type=int, default=DEFAULT_MAX_TURNS)
    run.add_argument('--reasoning-effort', choices=('auto', 'low', 'medium', 'high'), default=DEFAULT_REASONING_EFFORT,
                     help='Apply the same reasoning setting to the candidate and committed baseline')
    run.add_argument('--workers', type=int, choices=(1, 2), default=2)
    run.add_argument('--seed', type=int, default=0)
    run.add_argument('--output', type=Path, required=True)
    summary = sub.add_parser('summarize')
    summary.add_argument('output', type=Path)
    args = parser.parse_args()
    if args.command == 'run':
        if not 2 <= args.max_turns <= DEFAULT_MAX_TURNS:
            parser.error('Use 2-12 model turns')
        if not 1 <= args.repeat <= 5:
            parser.error('Use 1-5 repeats')
        run_cases(args)
    else:
        summarize(args.output)


if __name__ == '__main__':
    main()
