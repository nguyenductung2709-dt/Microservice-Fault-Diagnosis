"""Request-path structure compared across windows from trace samples.

Per window, sample traces in several equal slices (so a window is not
represented only by its last seconds) and summarize every (service,
operation) on those traces: calls per trace, span duration, and self time
(duration not covered by the span's own children). Calls per trace separates
"more calls" from "slower calls"; self time separates time spent inside a
component from time spent waiting on its children.
"""

import math

from incident import unix_ns, utc


SLICES = 4
GROUP_LIMIT = 8


def _union_length(intervals):
    total, end = 0, None
    for lower, upper in sorted(intervals):
        if end is None or lower > end:
            total += upper - lower
            end = upper
        elif upper > end:
            total += upper - end
            end = upper
    return total


def _summaries(traces):
    """Per (service, operation): list of (duration_ms, self_ms) and calls per trace."""
    spans_by_key, calls = {}, []
    for trace in traces:
        processes = trace.get('processes', {})
        spans = trace.get('spans', [])
        children = {}
        for span in spans:
            for reference in span.get('references', []):
                if reference.get('refType') == 'CHILD_OF':
                    children.setdefault(reference['spanID'], []).append(span)
        counts = {}
        for span in spans:
            key = (processes.get(span.get('processID'), {}).get('serviceName', 'unknown'), span['operationName'])
            start, duration = span['startTime'], span['duration']
            covered = _union_length([(max(start, c['startTime']), min(start + duration, c['startTime'] + c['duration']))
                                     for c in children.get(span['spanID'], [])
                                     if c['startTime'] < start + duration and c['startTime'] + c['duration'] > start])
            spans_by_key.setdefault(key, []).append((duration / 1000, max(0, duration - covered) / 1000))
            counts[key] = counts.get(key, 0) + 1
        calls.append(counts)
    return spans_by_key, calls


def _p95(values):
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, math.ceil(.95 * len(ordered)) - 1)] if ordered else None


class TracePathMeasurements:
    def compare_trace_paths(self, service, operation='', windows=None, traces_per_window=120):
        if not isinstance(service, str) or not service or not isinstance(operation, str):
            raise ValueError('Provide the entry service (and optionally its operation) whose traces should be sampled')
        if type(traces_per_window) is not int or not 20 <= traces_per_window <= 200:
            raise ValueError('traces_per_window must be an integer from 20 to 200')
        if not windows:
            lower, upper = self._window(self.incident.start_utc, self.incident.end_utc)
            edges = [lower + (upper - lower) * i // 4 for i in range(5)]
            windows = [{'label': f'b{i + 1}', 'start_utc': utc(edges[i]), 'end_utc': utc(edges[i + 1])} for i in range(4)]
        if len(windows) > 4:
            raise ValueError('Use at most four windows')
        aligned = self._windows(windows)
        per_slice = max(5, traces_per_window // SLICES)
        sources, summaries = [], []
        for window in aligned:
            lower, upper = unix_ns(window['start_utc']), unix_ns(window['end_utc'])
            traces, seen = [], set()
            for index in range(SLICES):
                a = lower + (upper - lower) * index // SLICES
                b = lower + (upper - lower) * (index + 1) // SLICES
                parameters = {'service': service, 'start': str(a // 1000), 'end': str(b // 1000), 'limit': per_slice}
                if operation:
                    parameters['operation'] = operation
                raw, source = self._fetch('jaeger', '/api/traces', parameters)
                kept = []
                for trace in raw.get('data') or []:
                    starts = [s['startTime'] * 1000 for s in trace.get('spans', [])]
                    # A trace belongs to the window in which it started.
                    if trace['traceID'] not in seen and starts and lower <= min(starts) < upper:
                        seen.add(trace['traceID'])
                        kept.append(trace)
                traces.extend(kept)
                # Keep provenance compact: identifiers, not full span payloads.
                source['response'] = {'trace_ids': [t['traceID'] for t in kept]}
                sources.append(source)
            summaries.append((window, traces, *_summaries(traces)))
        keys = set().union(*(s[2].keys() for s in summaries))

        def stats(summary, key):
            window, traces, spans, calls = summary
            values = spans.get(key, [])
            count = len(traces)
            return {'traces': count,
                    'calls_per_trace': sum(c.get(key, 0) for c in calls) / count if count else None,
                    'mean_ms': sum(v[0] for v in values) / len(values) if values else None,
                    'p95_ms': _p95([v[0] for v in values]),
                    'self_ms': sum(v[1] for v in values) / len(values) if values else None}

        table = {key: [stats(s, key) for s in summaries] for key in keys}

        def contribution(row):
            return (row['calls_per_trace'] or 0) * (row['self_ms'] or 0)

        def change(key, measure):
            rows = table[key]
            return max(abs(measure(row) - measure(rows[0])) for row in rows)

        by_time = sorted(keys, key=lambda k: change(k, contribution), reverse=True)
        by_calls = sorted(keys, key=lambda k: change(k, lambda r: r['calls_per_trace'] or 0), reverse=True)
        selected = list(dict.fromkeys([*by_time[:GROUP_LIMIT // 2], *by_calls[:GROUP_LIMIT // 2], *by_time]))[:GROUP_LIMIT]
        groups, rows = [], []
        for number, key in enumerate(selected, 1):
            group = f'p{number}'
            groups.append({'id': group, 'labels': {'span_service': key[0], 'span_operation': key[1]}})
            for window, row in zip(aligned, table[key]):
                rows.append({'label': f"{group}.{window['label']}", 'group': group,
                             'start_utc': window['start_utc'], 'end_utc': window['end_utc'],
                             **{k: (round(v, 3) if isinstance(v, float) else v) for k, v in row.items()},
                             'adequate_coverage': row['traces'] >= 50, 'warnings': []})
        return self._result({
            'service': service, 'operation': operation, 'groups': groups, 'windows': rows, 'partial': False,
            'omitted_span_kinds': max(0, len(keys) - len(selected)),
            'comparison_fields': {'calls_per_trace': {'units': 'spans/trace', 'quantity': 'operations_per_request'},
                                  'mean_ms': {'units': 'milliseconds', 'quantity': 'duration_per_operation'},
                                  'p95_ms': {'units': 'milliseconds', 'quantity': 'quantile'},
                                  'self_ms': {'units': 'milliseconds', 'quantity': 'self_duration_per_operation'}},
            'note': 'Sampled traces that started in each window, drawn evenly across the window. Groups are (service, operation) span kinds, '
                    'chosen by the largest change in calls per trace or in calls per trace x self time. calls_per_trace averages over all '
                    'sampled traces (0 when absent). self_ms is span time not covered by its child spans: time inside that component, '
                    'including local waiting, versus waiting on downstream calls. A sample estimates typical structure; it is not a full '
                    'population count, and a few extreme spans move mean_ms more than the typical request.'}, sources)
