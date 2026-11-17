#!/usr/bin/env python3
"""Build a self-contained HTML results dashboard from saved evaluations.

Reads each evaluation folder's runs, scores (summary.json, judgements.json,
review.json) and per-run metadata, then embeds them in one HTML page. Costs
are computed only for models listed in a price file; otherwise tokens are shown.

    .venv/bin/python -B agent/dashboard.py experiments/artifacts/evaluations/tests --output results/dashboard.html
"""

import argparse
import gzip
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = Path(__file__).with_name('dashboard_template.html')
MONITOR_NAMES = {'monitor-alerts': 'Alert rules', 'monitor-correlation': 'Correlation ranking'}
# The most-anomalous-service baseline only localizes and never names a mechanism,
# so its cause score is zero by construction; it is kept in summaries, not shown here.
HIDDEN_MODES = {'monitor-anomaly'}


def load_json(path, default=None):
    path = Path(path)
    if not path.exists():
        return default
    with (gzip.open(path, 'rt') if path.suffix == '.gz' else open(path)) as handle:
        return json.load(handle)


def variant(row, names):
    """Human-readable method name for a scored run."""
    mode = row['mode']
    if mode in MONITOR_NAMES:
        return MONITOR_NAMES[mode], 'baseline'
    sha = (row.get('source_sha256') or '')[:12]
    if sha in names:
        return names[sha], 'agent'
    return {'structured': 'Agent', 'native': 'Agent (native queries only)'}.get(mode, f'Agent snapshot {sha}'), 'agent'


def replay(output, preview_chars=320):
    """The agent's input, then each tool call with a short result preview, in transcript order.

    Model reasoning is stored encrypted, so the replay shows actions and results, not thoughts.
    """
    transcript = load_json(output / 'transcript.json', [])
    prompt = next((item.get('content', '') for item in transcript if item.get('role') == 'user'), '')
    if isinstance(prompt, list):
        prompt = ' '.join(part.get('text', '') for part in prompt if isinstance(part, dict))
    results = {item.get('call_id'): item.get('output', '') for item in transcript if item.get('type') == 'function_call_output'}
    steps, turn, last = [], 0, None
    for item in transcript:
        kind = item.get('type')
        if kind == 'function_call':
            if last != 'function_call':
                turn += 1  # consecutive calls in one response form one model turn
            raw = results.get(item.get('call_id'), '')
            try:
                parsed = json.loads(raw)
            except (TypeError, ValueError):
                parsed = {}
            steps.append({'turn': turn, 'tool': item.get('name'), 'arguments': item.get('arguments', ''),
                          'query_id': parsed.get('query_id'), 'status': parsed.get('status'),
                          'preview': raw[:preview_chars] + ('…' if len(raw) > preview_chars else '')})
        if kind in ('function_call', 'message'):
            last = kind
    return prompt, steps


def collect(folders, names):
    runs, evaluations, seen_monitors, stats = [], [], set(), {}
    for folder in folders:
        summary = load_json(folder / 'summary.json')
        if not summary:
            continue
        judgements = load_json(folder / 'judgements.json', {})
        evaluations.append(folder.name)
        for mode, splits in summary.get('by_split', {}).items():
            if mode in HIDDEN_MODES:
                continue
            test = splits.get('test', {})
            label = MONITOR_NAMES.get(mode) or {'structured': 'Agent', 'native': 'Agent (native queries only)'}.get(mode)
            if label and label not in stats and test.get('ci95_by_mechanism'):
                stats[label] = {'mechanism_ci': test['ci95_by_mechanism'].get('fault_mechanism_correct'),
                                'service_ci': test['ci95_by_mechanism'].get('service_localized')}
        for row in summary['runs']:
            if row.get('experiment_validation_passed') is False or row['mode'] in HIDDEN_MODES:
                continue
            if row['mode'] in MONITOR_NAMES:
                key = (row['case'], row['mode'])
                if key in seen_monitors:  # deterministic: one answer per case, however many evaluations include it
                    continue
                seen_monitors.add(key)
            label, kind = variant(row, names)
            output = Path(row['output']) if row.get('output') else None
            metadata = load_json(output / 'metadata.json', {}) if output else {}
            report = load_json(output / 'diagnosis.json', {}) if output else {}
            usage = metadata.get('usage', [])
            judged = judgements.get(row['id'], {})
            prompt, steps = replay(output) if output and kind == 'agent' else ('', [])
            runs.append({
                'evaluation': folder.name, 'id': row['id'], 'method': label, 'kind': kind,
                'model': row.get('model') if kind == 'agent' else None,
                'source': (row.get('source_sha256') or '')[:12] or None,
                'case': Path(row['case']).name, 'scenario': row['scenario'], 'split': row.get('split'),
                'collection': row.get('collection'), 'expected_mechanism': row.get('expected_mechanism'),
                'expected': row['expected_classification'], 'classification': row.get('classification'),
                'status': row.get('status'), 'incident_correct': row['incident_correct'],
                'service_correct': row.get('localization_service_auto'),
                'component_correct': row.get('localization_component_auto'),
                'mechanism_correct': row.get('mechanism_effective'),
                'mechanism_source': ('human' if row.get('mechanism_correct') is not None else
                                     'judge' if row.get('mechanism_judge') is not None else
                                     'rule' if kind == 'baseline' else None),
                'localized': row.get('localized_service') or '', 'mechanism': row.get('mechanism') or '',
                'summary': report.get('summary', ''), 'confidence': report.get('confidence'),
                'judge_rationale': judged.get('rationale', ''),
                'input_tokens': sum(u['input_tokens'] for u in usage),
                'cached_input_tokens': sum(u.get('cached_input_tokens') or 0 for u in usage),
                'output_tokens': sum(u['output_tokens'] for u in usage),
                'reasoning_tokens': sum(u.get('reasoning_tokens') or 0 for u in usage),
                'turns': len(usage), 'tool_calls': metadata.get('tool_calls', 0),
                'elapsed_seconds': metadata.get('elapsed_seconds'), 'error': row.get('error'),
                'input': prompt, 'steps': steps,
                'alternatives': report.get('alternatives', []), 'limitations': report.get('limitations', []),
                'claims': [{'kind': c.get('kind'), 'text': c.get('text'), 'queries': c.get('query_ids', [])}
                           for c in report.get('claims', [])],
            })
    return runs, evaluations, stats


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('evaluations', type=Path, nargs='+', help='Evaluation folders containing summary.json')
    parser.add_argument('--prices', type=Path, default=Path(__file__).with_name('model_prices.json'),
                        help='USD per million tokens per model; models without prices show tokens only')
    parser.add_argument('--name', action='append', default=[], metavar='SHA=NAME',
                        help='Display name for an agent source fingerprint (first 12 hex characters)')
    parser.add_argument('--output', type=Path, default=ROOT / 'results/dashboard.html')
    args = parser.parse_args()
    names = dict(item.split('=', 1) for item in args.name)
    runs, evaluations, stats = collect([f for f in args.evaluations if f.is_dir()], names)
    prices = {k: v for k, v in load_json(args.prices, {}).items() if not k.startswith('_')}
    data = {'runs': runs, 'evaluations': evaluations, 'prices': prices, 'stats': stats}
    page = TEMPLATE.read_text().replace('/*DASHBOARD_DATA*/null', json.dumps(data, separators=(',', ':')).replace('</', '<\\/'))
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(page)
    print(f'{args.output}: {len(runs)} runs from {len(evaluations)} evaluations')


if __name__ == '__main__':
    main()
