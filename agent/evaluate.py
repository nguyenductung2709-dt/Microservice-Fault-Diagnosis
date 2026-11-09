#!/usr/bin/env python3
"""Repeat blind agent investigations and summarize machine checks plus explicit human review."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import datetime
import json
import os
from pathlib import Path
import random
import subprocess
import sys

from agent import DEFAULT_MODEL, load_environment


ROOT = Path(__file__).resolve().parents[1]


def score(run, review=None):
    output = Path(run['output'])
    metadata = json.loads((output / 'metadata.json').read_text()) if (output / 'metadata.json').exists() else {}
    report = json.loads((output / 'diagnosis.json').read_text()) if (output / 'diagnosis.json').exists() else None
    # Only the evaluator reads private control data, after the subprocess exits.
    truth = json.loads((Path(run['case']) / 'control/ground_truth.json').read_text())
    expected = 'healthy' if truth['scenario'] == 'healthy' else 'degraded'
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
            'measurement_checkpoint_passed': any(c['action'] == 'measurements_present' for c in checkpoints),
            'measurement_retries': sum(c['action'] == 'request_measurement' for c in checkpoints), 'status': metadata.get('status', 'failed'), 'expected_classification': expected,
            'classification': report['classification'] if report else None,
            'incident_correct': report['classification'] == expected if report else False,
            'mechanism_correct': mechanism, 'localization_correct': localization,
            'localized_service': report.get('localized_service', '') if report else '',
            'mechanism_type': report.get('mechanism_type', 'unresolved') if report else None,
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
        checked = [r for r in subset if r['mechanism_correct'] is not None]
        located = [r for r in subset if r['localization_correct'] is not None]
        faults = [r for r in subset if r['expected_classification'] == 'degraded']
        fault_checked = [r for r in faults if r['mechanism_correct'] is not None]
        audited = [r for r in subset if r['unsupported_claim_indices'] is not None]
        groups[mode] = dict(runs=len(subset), completed=sum(r['status'] == 'completed' for r in subset),
                            incident_correct=sum(r['incident_correct'] for r in subset),
                            localization_reviewed=len(located), localization_correct=sum(r['localization_correct'] for r in located),
                            fault_runs=len(faults), fault_mechanism_reviewed=len(fault_checked),
                            fault_mechanism_correct=sum(r['mechanism_correct'] for r in fault_checked),
                            mechanism_reviewed=len(checked), mechanism_correct=sum(r['mechanism_correct'] for r in checked),
                            claims_reviewed_runs=len(audited), unsupported_claims=sum(len(r['unsupported_claim_indices']) for r in audited),
                            tool_errors=sum(r['tool_errors'] for r in subset),
                            input_tokens=sum(r['input_tokens'] for r in subset), output_tokens=sum(r['output_tokens'] for r in subset))
    result = {'method': 'Blind model subprocesses. Automatic incident classification and completion checks. Mechanisms and unsupported claims require explicit human review; null is pending, never a pass. Historical-window repeats assess run variability, not generalization to new faults.',
              'groups': groups, 'runs': rows}
    (folder / 'summary.json').write_text(json.dumps(result, indent=2) + '\n')
    print(json.dumps(groups, indent=2))


def run_cases(args):
    args.output.mkdir(parents=True, exist_ok=False)
    jobs = [dict(id=f'{mode}-{case.name}-{repeat + 1}', case=str(case.resolve()), mode=mode,
                 output=str((args.output / f'{mode}-{case.name}-{repeat + 1}').resolve()))
            for mode in (('structured', 'native') if args.compare_native else ('structured',))
            for case in args.cases for repeat in range(args.repeat)]
    if len({job['id'] for job in jobs}) != len(jobs):
        raise ValueError('Case directory names must be distinct')
    random.Random(args.seed).shuffle(jobs)
    (args.output / 'runs.json').write_text(json.dumps(jobs, indent=2) + '\n')
    def execute(job):
        command = [sys.executable, '-B', str(ROOT / 'agent/agent.py'), job['case'], '--model', args.model,
                   '--max-turns', str(args.max_turns), '--output', job['output']]
        if job['mode'] == 'native':
            command.append('--native-queries')
        with (args.output / (job['id'] + '.log')).open('w') as log:
            result = subprocess.run(command, stdout=log, stderr=log, cwd=ROOT)
        print(job['id'], 'completed' if result.returncode == 0 else 'failed', flush=True)
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        list(pool.map(execute, jobs))
    # Private expected mechanisms are provided to the human reviewer only after all model runs.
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
    run.add_argument('--compare-native', action='store_true', help='Ablate only structured aggregations; schema, ledger and budget are retained')
    run.add_argument('--model', default=os.getenv('OPENAI_DEFAULT_MODEL', DEFAULT_MODEL))
    run.add_argument('--max-turns', type=int, default=12)
    run.add_argument('--workers', type=int, choices=(1, 2), default=2)
    run.add_argument('--seed', type=int, default=0)
    run.add_argument('--output', type=Path, required=True)
    summary = sub.add_parser('summarize')
    summary.add_argument('output', type=Path)
    args = parser.parse_args()
    if args.command == 'run':
        if not 1 <= args.repeat <= 5:
            parser.error('Use 1-5 repeats')
        run_cases(args)
    else:
        summarize(args.output)


if __name__ == '__main__':
    main()
