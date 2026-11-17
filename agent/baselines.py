#!/usr/bin/env python3
"""Monitoring baselines for the RCA agent, computed from a case's exported metrics.

Each baseline sees what the agent sees: the reported symptom window and the
monitoring data. None reads phase boundaries or ground truth. Thresholds are
fixed, conventional values; adjust them only on dev cases.

- anomaly: rank services by how much their own server latency rose (APM-style
  "most anomalous service").
- alerts: static alert rules (errors, CPU throttling, CPU usage at least doubled,
  doubled latency, doubled dependency latency, tripled dependency work); report
  the loudest alert.
- correlation: rank anomalous candidate signals by correlation with the
  entrypoint latency and read the mechanism off the top signal's type.
"""

import argparse
import datetime
import gzip
import json
import math
from pathlib import Path
import statistics

METHODS = ('anomaly', 'alerts', 'correlation')
# A shift counts only if it is large in robust z, relative, and absolute terms.
Z_MIN, RELATIVE_MIN = 4.0, .3
ABSOLUTE_MIN = {'latency': 2.0, 'errors': .5, 'throttle': .01, 'cpu': .02, 'dependency_latency': 2.0, 'dependency_rate': 1.0}
MECHANISM = {'dependency_latency': 'dependency_latency', 'dependency_rate': 'cache_churn', 'throttle': 'cpu_throttling'}
# A high-CPU-usage alert points at extra computation in that service. Added to the
# alert rules only (2026-11-17), with thresholds fixed before re-scoring any case.
ALERT_MECHANISM = {**MECHANISM, 'cpu': 'extra_computation'}
CPU_ALERT_RATIO, CPU_ALERT_CORES = 2.0, .1


def load(case):
    case = Path(case)
    incident = json.loads((case / 'agent_input/incident.json').read_text())
    path = case / 'agent_input/metrics.json.gz'
    with (gzip.open(path, 'rt') if path.exists() else open(case / 'agent_input/metrics.json')) as handle:
        series = json.load(handle)['response']['data']['result']
    start, end = (datetime.datetime.fromisoformat(incident[k]).timestamp() for k in ('start_utc', 'end_utc'))
    return incident, series, start, end


def signals(series, start, end):
    """Per-bucket derived signals keyed by (kind, service, detail)."""
    stamps = sorted({float(t) for row in series for t, _ in row['values'] if start <= float(t) <= end})
    index = {t: i for i, t in enumerate(stamps)}
    width = [b - a for a, b in zip(stamps, stamps[1:])]
    totals = {}

    def add(key, row):
        points = sorted((float(t), float(v)) for t, v in row['values'] if float(t) in index)
        bucket = totals.setdefault(key, [None] * len(width))
        for (t0, v0), (t1, v1) in zip(points, points[1:]):
            i = index[t0]
            if index[t1] != i + 1 or not all(map(math.isfinite, (v0, v1))):
                continue
            bucket[i] = (bucket[i] or 0) + (v1 - v0 if v1 >= v0 else v1)  # counter reset

    for row in series:
        m, name = row['metric'], row['metric'].get('__name__', '')
        service = m.get('service_name', '')
        if name in ('http_server_request_duration_seconds_count', 'rpc_server_call_duration_seconds_count',
                    'http_server_request_duration_seconds_sum', 'rpc_server_call_duration_seconds_sum'):
            add(('calls' if name.endswith('_count') else 'seconds', service, ''), row)
            failed = m.get('http_response_status_code', '200') != '200' or m.get('rpc_response_status_code', 'OK') != 'OK'
            if name.endswith('_count') and failed:
                add(('failed', service, ''), row)
        elif name == 'cgroup_cpu_throttled_seconds_total':
            add(('throttled', service, ''), row)
        elif name == 'cgroup_cpu_usage_seconds_total':
            add(('used', service, ''), row)
        elif name.startswith('dependency_operation_duration_seconds_') and m.get('parent_rpc_service'):
            if name.endswith('_count'):
                add(('dependency_calls', service, m.get('dependency_name', '')), row)
            elif name.endswith('_sum'):
                add(('dependency_seconds', service, m.get('dependency_name', '')), row)

    def ratio(a, b, scale=1.0):
        return [x / y * scale if x is not None and y else None for x, y in zip(a, b)]

    out = {}
    for (kind, service, detail), values in totals.items():
        if kind == 'calls':
            out[('latency', service, '')] = ratio(totals.get(('seconds', service, ''), [None] * len(values)), values, 1000)
            failed = totals.get(('failed', service, ''), [0] * len(values))
            out[('errors', service, '')] = [(f or 0) / w for f, w in zip(failed, width)]
        elif kind == 'throttled':
            out[('throttle', service, '')] = ratio(values, width)
        elif kind == 'used':
            out[('cpu', service, '')] = ratio(values, width)
        elif kind == 'dependency_calls':
            out[('dependency_latency', service, detail)] = ratio(totals.get(('dependency_seconds', service, detail), [None] * len(values)), values, 1000)
            out[('dependency_rate', service, detail)] = ratio(values, width)
    return out


def shift(values, window=6):
    """Largest increase of a sliding window over the median of the remaining buckets."""
    best = None
    present = [v for v in values if v is not None]
    if len(present) < 5:
        return None
    window = max(2, min(window, len(values) // 3))
    for k in range(len(values) - window + 1):
        inside = [v for v in values[k:k + window] if v is not None]
        rest = [v for i, v in enumerate(values) if v is not None and not k <= i < k + window]
        if len(inside) < 2 or len(rest) < 3:
            continue
        median = statistics.median(rest)
        mad = statistics.median(abs(v - median) for v in rest)
        mean = sum(inside) / len(inside)
        candidate = {'start_bucket': k, 'median': median, 'window_mean': mean, 'increase': mean - median,
                     'relative': (mean - median) / abs(median) if median else (math.inf if mean > median else 0)}
        candidate['z'] = (mean - median) / max(1.4826 * mad, .05 * abs(median), 1e-9)
        if best is None or candidate['z'] > best['z']:
            best = candidate
    return best


def anomalous(kind, change):
    return bool(change and change['z'] >= Z_MIN and change['relative'] >= RELATIVE_MIN and change['increase'] >= ABSOLUTE_MIN[kind])


def describe(key, change):
    kind, service, detail = key
    return {'signal': kind, 'service': service, 'dependency': detail or None,
            **{k: round(v, 4) if isinstance(v, float) and math.isfinite(v) else v for k, v in change.items()}}


def correlation(a, b):
    pairs = [(x, y) for x, y in zip(a, b) if x is not None and y is not None]
    if len(pairs) < 4:
        return None
    xs, ys = zip(*pairs)
    mx, my = sum(xs) / len(xs), sum(ys) / len(ys)
    sx, sy = math.sqrt(sum((x - mx) ** 2 for x in xs)), math.sqrt(sum((y - my) ** 2 for y in ys))
    return sum((x - mx) * (y - my) for x, y in pairs) / (sx * sy) if sx and sy else None


def answer(classification, key=None, mechanism='unknown', evidence=()):
    kind, service, detail = key or ('', '', '')
    return {'classification': classification, 'localized_service': f'{service} ({detail})' if detail else service,
            'mechanism_family': mechanism, 'evidence': list(evidence)}


def diagnose(case):
    _, series, start, end = load(case)
    data = signals(series, start, end)
    changes = {key: shift(values) for key, values in data.items()}
    hits = {key: c for key, c in changes.items() if anomalous(key[0], c)}
    symptom_key = ('latency', 'frontend', '')
    detected = symptom_key in hits
    status = 'degraded' if detected else 'healthy'
    results = {}

    # 1. Most anomalous service by its own server latency.
    ranked = sorted(((c['z'], k) for k, c in hits.items() if k[0] == 'latency' and k[1] != 'frontend'), reverse=True)
    key = ranked[0][1] if ranked else (symptom_key if detected else None)
    results['anomaly'] = answer(status, key if detected else None,
                                evidence=[describe(k, hits[k]) for _, k in ranked[:3]])

    # 2. Static alert rules; the loudest fired alert (excluding the entrypoint symptom) is reported.
    alerts = []
    for k, c in changes.items():
        if not c:
            continue
        kind = k[0]
        fired = (kind == 'errors' and c['window_mean'] >= ABSOLUTE_MIN['errors'] or
                 kind == 'throttle' and c['window_mean'] >= .1 or
                 kind == 'cpu' and c['window_mean'] >= CPU_ALERT_RATIO * c['median'] and c['increase'] >= CPU_ALERT_CORES or
                 kind in ('latency', 'dependency_latency') and c['window_mean'] >= 2 * c['median'] and c['increase'] >= 5 or
                 kind == 'dependency_rate' and c['window_mean'] >= 3 * c['median'] and c['increase'] >= ABSOLUTE_MIN['dependency_rate'])
        if fired:
            alerts.append((c['z'], k))
    alerts.sort(reverse=True)
    specific = [a for a in alerts if a[1] != symptom_key]
    if specific:
        key = specific[0][1]
        # Read alerts together, as an on-call engineer would: when the loudest alert
        # is plain latency, a cause-naming alert on the same service explains it.
        if key[0] not in ALERT_MECHANISM:
            named = [k for _, k in specific if k[1] == key[1] and k[0] in ALERT_MECHANISM]
            key = named[0] if named else key
        results['alerts'] = answer('degraded', key, ALERT_MECHANISM.get(key[0], 'unknown'), [describe(k, changes[k]) for _, k in alerts[:5]])
    else:
        results['alerts'] = answer('degraded' if alerts else 'healthy', symptom_key if alerts else None,
                                   evidence=[describe(k, changes[k]) for _, k in alerts[:5]])

    # 3. Correlation of anomalous candidate signals with entrypoint latency.
    symptom = data.get(symptom_key, [])
    ranked = []
    for k, c in hits.items():
        if k == symptom_key or k[0] == 'errors' or (k[0] == 'latency' and k[1] == 'frontend'):
            continue
        r = correlation(data[k], symptom)
        if r is not None:
            ranked.append((r, k))
    # Near-ties prefer signals that name a mechanism over generic latency or CPU use.
    ranked.sort(key=lambda item: (round(item[0], 2), item[1][0] in MECHANISM), reverse=True)
    key = ranked[0][1] if ranked and detected else (symptom_key if detected else None)
    results['correlation'] = answer(status, key, MECHANISM.get(key[0], 'unknown') if key else 'unknown',
                                    [{**describe(k, hits[k]), 'correlation': round(r, 3)} for r, k in ranked[:3]])
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('cases', type=Path, nargs='+')
    parser.add_argument('--output', type=Path, required=True, help='JSON file for baseline answers')
    args = parser.parse_args()
    answers = {str(case.resolve()): diagnose(case) for case in args.cases}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(answers, indent=2) + '\n')
    for case, result in answers.items():
        print(Path(case).name, {m: (r['classification'], r['localized_service'], r['mechanism_family']) for m, r in result.items()})


if __name__ == '__main__':
    main()
