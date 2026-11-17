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
import baselines
from scoring import localization as locate, mechanism_family
from statistics_utils import bootstrap_mean_ci, case_scores, cluster_bootstrap_ci, paired_difference


ROOT = Path(__file__).resolve().parents[1]
MONITORS = tuple('monitor-' + method for method in baselines.METHODS)


def recorded_split(truth):
    """Recorded split, or the catalog split for cases collected before splits existed."""
    if truth.get('split'):
        return truth['split']
    sys.path.insert(0, str(ROOT / 'experiments'))
    from faults import SCENARIOS
    return SCENARIOS.get(truth['scenario'], {}).get('split', 'unassigned')


def split_of(truth):
    """Test cases were recorded in three collections (test, test-v2, test-v3) and form one test set."""
    split = recorded_split(truth)
    return 'test' if split.startswith('test') else split


def expected_mechanism(truth):
    """The expected fault mechanism, or the control's expected outcome."""
    return truth.get('expected_diagnosis', {}).get('mechanism') or ('healthy' if truth['scenario'] == 'healthy' else truth['scenario'])


def collection_of(truth):
    """Which test collection a case was recorded in (1, 2 or 3); None outside the test set."""
    split = recorded_split(truth)
    if not split.startswith('test'):
        return None
    return int(split[len('test-v'):]) if split.startswith('test-v') else 1


def score(run, review=None, judgements=None):
    if run['mode'] in MONITORS:
        return score_monitor(run)
    return score_agent(run, review, judgements)


def score_agent(run, review=None, judgements=None):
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
    service_auto, component_auto = locate(truth.get('expected_diagnosis', {}).get('component'),
                                                report.get('localized_service', '') if report else '')
    judged = (judgements or {}).get(run['id'], {}).get('mechanism_correct')
    return {**run, 'scenario': truth['scenario'], 'split': split_of(truth), 'collection': collection_of(truth),
            'expected_mechanism': expected_mechanism(truth), 'localization_service_auto': service_auto, 'localization_component_auto': component_auto,
            'mechanism_judge': judged, 'mechanism_effective': mechanism if mechanism is not None else judged,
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


def score_monitor(run):
    truth = json.loads((Path(run['case']) / 'control/ground_truth.json').read_text())
    audit_path = Path(run['case']) / 'control/validation-audit.json'
    audit = json.loads(audit_path.read_text()) if audit_path.exists() else None
    expected = truth.get('expected_classification', 'healthy' if truth['scenario'] == 'healthy' else 'degraded')
    answer = run['answer']
    service_auto, component_auto = locate(truth.get('expected_diagnosis', {}).get('component'), answer['localized_service'])
    family = mechanism_family(truth.get('expected_diagnosis', {}).get('mechanism'))
    correct = answer['mechanism_family'] == family if expected == 'degraded' else answer['classification'] == expected
    return {**run, 'scenario': truth['scenario'], 'split': split_of(truth), 'collection': collection_of(truth), 'expected_mechanism': expected_mechanism(truth), 'status': 'completed',
            'experiment_validation_passed': False if audit and not audit['passed'] else truth.get('validation', {}).get('passed'),
            'expected_classification': expected, 'classification': answer['classification'],
            'incident_correct': answer['classification'] == expected,
            'localized_service': answer['localized_service'], 'mechanism': answer['mechanism_family'],
            'localization_service_auto': service_auto, 'localization_component_auto': component_auto,
            'mechanism_correct': None, 'localization_correct': None, 'mechanism_judge': None, 'mechanism_effective': correct,
            'unsupported_claim_indices': None, 'source_matches_frozen': None, 'tool_errors': 0, 'input_tokens': 0, 'output_tokens': 0}


def latency(rows):
    """Median and 90th-percentile investigation time in seconds over runs that recorded it."""
    times = sorted(r['elapsed_seconds'] for r in rows if isinstance(r.get('elapsed_seconds'), (int, float)))
    if not times:
        return None
    pick = lambda q: times[min(len(times) - 1, int(q * (len(times) - 1) + .5))]
    return {'median_seconds': round(pick(.5), 1), 'p90_seconds': round(pick(.9), 1), 'runs': len(times)}


def group_metrics(subset):
    eligible = [r for r in subset if r['experiment_validation_passed'] is not False]
    faults = [r for r in eligible if r['expected_classification'] == 'degraded']
    controls = [r for r in eligible if r['expected_classification'] == 'healthy']
    judged = [r for r in faults if r['mechanism_effective'] is not None]
    both = [r for r in eligible if r['mechanism_correct'] is not None and r['mechanism_judge'] is not None]
    return dict(valid_experiments=len(eligible), incident_correct=sum(r['incident_correct'] for r in eligible),
                fault_runs=len(faults), control_runs=len(controls),
                control_false_alarms=sum(r['classification'] == 'degraded' for r in controls),
                service_localized=sum(bool(r['localization_service_auto']) for r in faults),
                component_localized=sum(bool(r['localization_component_auto']) for r in faults),
                fault_mechanism_scored=len(judged), fault_mechanism_correct=sum(r['mechanism_effective'] for r in judged),
                judge_human_pairs=len(both), judge_human_agreement=sum(r['mechanism_correct'] == r['mechanism_judge'] for r in both),
                latency=latency(eligible),
                # Case-level 95% intervals: repeats of one case are not independent evidence.
                ci95={name: bootstrap_mean_ci(case_scores(rows, outcome)) for name, rows, outcome in (
                    ('incident_correct', eligible, lambda r: r['incident_correct']),
                    ('service_localized', faults, lambda r: bool(r['localization_service_auto'])),
                    ('component_localized', faults, lambda r: bool(r['localization_component_auto'])),
                    ('fault_mechanism_correct', judged, lambda r: r['mechanism_effective']),
                    ('control_correct', controls, lambda r: r['incident_correct']))},
                # Mechanism-level intervals: mild/decoy/timing variants of one mechanism are not independent.
                ci95_by_mechanism={name: cluster_bootstrap_ci(case_scores(rows, outcome), {r['case']: r.get('expected_mechanism', r['scenario']) for r in rows})
                                   for name, rows, outcome in (
                    ('fault_mechanism_correct', judged, lambda r: r['mechanism_effective']),
                    ('service_localized', faults, lambda r: bool(r['localization_service_auto'])))},
                by_mechanism={m: dict(runs=len(rs), correct=sum(bool(primary_outcome(r)) for r in rs),
                                      cases=len({r['case'] for r in rs}))
                              for m in sorted({r.get('expected_mechanism', r['scenario']) for r in eligible})
                              for rs in [[r for r in eligible if r.get('expected_mechanism', r['scenario']) == m]]})


def primary_outcome(row):
    """Faults: the mechanism (why); controls: no false alarm."""
    return row['incident_correct'] if row['expected_classification'] == 'healthy' else row['mechanism_effective']


def compare(first, second, split):
    """Paired comparison of two scored groups ('<evaluation folder>:<mode>') on their shared cases."""
    groups = []
    for spec in (first, second):
        folder, _, mode = spec.rpartition(':')
        rows = [r for r in json.loads((Path(folder) / 'summary.json').read_text())['runs']
                if r['mode'] == mode and r['split'] == split and r['experiment_validation_passed'] is not False]
        if not rows:
            raise ValueError(f'No {split} runs for {spec}')
        groups.append(rows)
    result = {'first': first, 'second': second, 'split': split}
    for name, outcome in (('primary', primary_outcome), ('incident_correct', lambda r: r['incident_correct']),
                          ('fault_mechanism_correct', lambda r: r['mechanism_effective'] if r['expected_classification'] == 'degraded' else None)):
        a, b = (case_scores(rows, outcome) for rows in groups)
        result[name] = {'first': bootstrap_mean_ci(a), 'second': bootstrap_mean_ci(b), 'difference': paired_difference(a, b)}
    print(json.dumps(result, indent=2))
    return result


def summarize(folder):
    runs = json.loads((folder / 'runs.json').read_text())
    review_path = folder / 'review.json'
    review = json.loads(review_path.read_text()) if review_path.exists() else {}
    judgement_path = folder / 'judgements.json'
    judgements = json.loads(judgement_path.read_text()) if judgement_path.exists() else {}
    # Monitoring baselines are deterministic and read only the case's exported monitoring data.
    cases = sorted({run['case'] for run in runs if run['mode'] not in MONITORS})
    runs = [run for run in runs if run['mode'] not in MONITORS] + [
        dict(id=f'{mode}-{Path(case).name}', case=case, mode=mode, answer=answer)
        for case in cases for method, answer in baselines.diagnose(case).items() for mode in ['monitor-' + method]]
    rows = [score(run, review, judgements) for run in runs]
    groups, by_split, by_collection = {}, {}, {}
    for mode in sorted({r['mode'] for r in rows}):
        by_split[mode] = {split: group_metrics([r for r in rows if r['mode'] == mode and r['split'] == split])
                          for split in sorted({r['split'] for r in rows if r['mode'] == mode})}
        collections = sorted({r['collection'] for r in rows if r['mode'] == mode and r['collection'] is not None})
        if len(collections) > 1:
            by_collection[mode] = {str(c): group_metrics([r for r in rows if r['mode'] == mode and r['collection'] == c])
                                   for c in collections}
    for mode in sorted({r['mode'] for r in rows} - set(MONITORS)):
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
    result = {'method': 'Blind model subprocesses. Automatic incident classification and completion checks. Mechanisms and unsupported claims require explicit reviewer assessment; null is pending, never a pass. '
                        'by_split scores localization by rule (first named service; exact component), fault mechanisms by human review where present and otherwise by the LLM judge, '
                        'and monitoring baselines by mechanism family. Report test-split results only from a frozen agent. Historical-window repeats assess run variability, not generalization to new faults.',
              'groups': groups, 'by_split': by_split, 'by_collection': by_collection, 'runs': rows}
    (folder / 'summary.json').write_text(json.dumps(result, indent=2) + '\n')
    print(json.dumps(by_split, indent=2))


def judge_runs(folder, model):
    from openai import OpenAI
    from judge import judge
    client = OpenAI()
    path = folder / 'judgements.json'
    judgements = json.loads(path.read_text()) if path.exists() else {}
    for run in json.loads((folder / 'runs.json').read_text()):
        report_path = Path(run['output']) / 'diagnosis.json'
        if run['id'] in judgements or not report_path.exists():
            continue
        truth = json.loads((Path(run['case']) / 'control/ground_truth.json').read_text())
        expected = {'classification': truth.get('expected_classification', 'healthy' if truth['scenario'] == 'healthy' else 'degraded'),
                    **truth.get('expected_diagnosis', {})}
        judgements[run['id']] = judge(client, model, expected, json.loads(report_path.read_text()))
        path.write_text(json.dumps(judgements, indent=2) + '\n')  # keep progress if interrupted
        print(run['id'], judgements[run['id']]['mechanism_correct'], flush=True)
    summarize(folder)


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
        modes = ([] if args.baseline_only else ['structured']) + (['native'] if args.compare_native else []) + (['baseline'] if baseline_path else [])
        if not modes:
            raise ValueError('--baseline-only requires --baseline-ref or --baseline-snapshot')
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
    run.add_argument('--baseline-only', action='store_true', help='Run only the baseline/snapshot variant, e.g. for an ablation of a frozen agent')
    run.add_argument('--compare-native', action='store_true', help='Ablate structured aggregations; schema tools, report validation and budget are retained')
    run.add_argument('--model', default=os.getenv('OPENAI_DEFAULT_MODEL', DEFAULT_MODEL))
    run.add_argument('--max-turns', type=int, default=DEFAULT_MAX_TURNS)
    run.add_argument('--reasoning-effort', choices=('auto', 'low', 'medium', 'high'), default=DEFAULT_REASONING_EFFORT,
                     help='Apply the same reasoning setting to the candidate and committed baseline')
    run.add_argument('--workers', type=int, choices=(1, 2, 3, 4), default=2)
    run.add_argument('--seed', type=int, default=0)
    run.add_argument('--output', type=Path, required=True)
    summary = sub.add_parser('summarize')
    summary.add_argument('output', type=Path)
    comparing = sub.add_parser('compare', help='Paired, case-level comparison of two scored groups on shared cases')
    comparing.add_argument('first', help='<evaluation folder>:<mode>, e.g. .../evaluations/tests:structured')
    comparing.add_argument('second')
    comparing.add_argument('--split', default='test')
    judging = sub.add_parser('judge', help='Grade fault mechanisms with an LLM judge; human review still overrides')
    judging.add_argument('output', type=Path)
    judging.add_argument('--judge-model', default=os.getenv('OPENAI_JUDGE_MODEL', DEFAULT_MODEL))
    args = parser.parse_args()
    if args.command == 'run':
        if not 2 <= args.max_turns <= DEFAULT_MAX_TURNS:
            parser.error('Use 2-12 model turns')
        if not 1 <= args.repeat <= 5:
            parser.error('Use 1-5 repeats')
        run_cases(args)
    elif args.command == 'compare':
        compare(args.first, args.second, args.split)
    elif args.command == 'judge':
        judge_runs(args.output, args.judge_model)
    else:
        summarize(args.output)


if __name__ == '__main__':
    main()
