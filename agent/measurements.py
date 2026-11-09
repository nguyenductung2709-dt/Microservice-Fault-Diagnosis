"""Schema discovery and structured, backend-computed window comparisons."""

import json
import math
import re

from incident import unix_ns, utc
from dependencies import DependencyMeasurements
from evidence import metric_units, log_units


def identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]*", value):
        raise ValueError(f"Invalid label or parsed field name: {value!r}")
    return value


def matchers(filters):
    if len(filters) > 12 or len({f['field'] for f in filters}) != len(filters):
        raise ValueError("Use at most 12 distinct equality filters")
    return [(identifier(f['field']), json.dumps(str(f['value']))) for f in filters]




class Measurements(DependencyMeasurements):
    # Imported lazily to keep the transport and query result type in monitoring.py.
    @staticmethod
    def _result(data, sources):
        from monitoring import QueryResult
        return QueryResult(data, sources)

    def discover_schema(self, backend, service="", metric="", start_utc="", end_utc=""):
        start = start_utc or self.incident.start_utc
        end = end_utc or self.incident.end_utc
        lower, upper = self._window(start, end)
        if backend == "dependencies":
            return self.discover_dependencies(service, start, end)
        if backend == "metrics":
            if not metric:
                return self.query_metrics("", start, end)
            if not re.fullmatch(r"[a-zA-Z_:][a-zA-Z0-9_:]*", metric):
                raise ValueError("Provide an exact metric name")
            selector = metric + ('{service_name=' + json.dumps(service) + '}' if service else '')
            raw, source = self._fetch("prometheus", "/api/v1/series", {
                "match[]": selector, "start": start, "end": end, "limit": 51})
            if not raw["data"] and not metric.endswith(("_count", "_sum", "_bucket")):
                raw, family_source = self._fetch("prometheus", "/api/v1/series", {"match[]": metric + "_count" + ('{service_name=' + json.dumps(service) + '}' if service else ''), "start": start, "end": end, "limit": 51})
                family_source["base_metric_probe"] = source
                source = family_source
            rows, partial = self._take(raw["data"], 50, source)
            labels = {}
            for row in rows:
                for key, value in row.items():
                    if key != "__name__":
                        labels.setdefault(key, set()).add(value)
            result = self._result({"metric": metric, "labels": {k: sorted(v)[:12] for k, v in labels.items()},
                                 "sampled_series": len(rows), "partial": partial or len(raw['data']) >= 51,
                                 "note": "Observed label values are a sample. Missing labels cannot be used as filters on this metric."}, [source])
            if not hasattr(self, '_metric_schemas'):
                self._metric_schemas = {}
            self._metric_schemas[(metric, service)] = result
            return result
        if backend == "traces":
            if not service:
                return self.find_traces("", "", start, end)
            raw, source = self._fetch("jaeger", "/api/operations", {"service": service})
            rows, partial = self._take(raw["data"], 100, source)
            return self._result({"service": service, "operations": rows, "partial": partial,
                                 "note": "Exact operation names from Jaeger; catalog is not restricted to the incident window."}, [source])
        if backend != "logs":
            raise ValueError("Choose backend metrics, logs, traces, or dependencies")
        labels, first = self._fetch("loki", "/loki/api/v1/labels", {"start": str(lower), "end": str(upper)})
        self._indexed_log_labels = set(labels["data"])
        if not service:
            services, second = self._fetch("loki", "/loki/api/v1/label/service_name/values", {"start": str(lower), "end": str(upper)})
            return self._result({"indexed_labels": labels["data"], "service_names": services["data"]}, [first, second])
        # No | json here: stream labels must remain distinguishable from extracted fields.
        selector = '{job="hotel-reservation",service_name=' + json.dumps(service) + '}'
        sources, fields, events, sampled = [first], {}, set(), 0
        for direction in ("forward", "backward"):
            raw, source = self._fetch("loki", "/loki/api/v1/query_range", {
                "query": selector, "start": str(lower), "end": str(upper - 1), "limit": 20, "direction": direction})
            sources.append(source)
            for stream in raw["data"]["result"]:
                for _, line, *_ in stream["values"]:
                    try:
                        record = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(record, dict):
                        continue
                    sampled += 1
                    for key, value in record.items():
                        parsed = re.sub(r"[^a-zA-Z0-9_]", "_", key)
                        info = fields.setdefault(key, {"json_field": key, "parsed_field": parsed, "types": set()})
                        info['types'].add(type(value).__name__)
                    if isinstance(record.get("event"), str):
                        events.add(record['event'])
        result = self._result({"service": service, "indexed_labels": labels["data"],
                             "json_fields": [{**v, "types": sorted(v['types'])} for v in fields.values()],
                             "event_examples": sorted(events), "sampled_logs": sampled, "partial": True,
                             "note": "Field/event discovery samples early and late logs. It is not a complete schema. "
                                     "Only indexed_labels belong inside {...}; parsed_field names go after | json. "
                                     "aggregate_logs handles extraction and equality filters automatically."}, sources)
        if not hasattr(self, '_log_schemas'):
            self._log_schemas = {}
        self._log_schemas[service] = result
        return result

    def _windows(self, windows):
        if not windows:
            windows = [{"label": "observation", "start_utc": self.incident.start_utc, "end_utc": self.incident.end_utc}]
        if not 1 <= len(windows) <= 6:
            raise ValueError("Provide one to six windows, or [] to summarize the whole observation window")
        result = []
        for window in windows:
            lower, upper = self._window(window['start_utc'], window['end_utc'])
            # Round inward to the range-duration precision supported by the
            # backends. Never make the agent do timestamp arithmetic or expand
            # the requested observation interval.
            aligned_lower = ((lower + 999999) // 1000000) * 1000000
            aligned_upper = (upper // 1000000) * 1000000
            if aligned_upper - aligned_lower < 1000000000:
                raise ValueError("Comparison windows must cover at least one second after millisecond alignment")
            result.append({**window, "requested_start_utc": window['start_utc'], "requested_end_utc": window['end_utc'],
                           "start_utc": utc(aligned_lower), "end_utc": utc(aligned_upper),
                           "duration_ms": (aligned_upper - aligned_lower) // 1000000})
        return result

    @staticmethod
    def _scalar(raw):
        if raw['data']['resultType'] != 'vector':
            raise ValueError("Expected a numeric instant-vector aggregation")
        rows = raw['data']['result']
        if not rows:
            return None
        if len(rows) != 1:
            raise ValueError("Expected one aggregate value")
        value = float(rows[0]['value'][1])
        return value if math.isfinite(value) else None

    def _compare(self, windows, build, backend, kind):
        rows, sources = [], []
        for window in self._windows(windows):
            query = build(window['duration_ms'])
            # Use native range semantics (start, end], consistently in every window.
            raw, source = self._fetch(backend, '/loki/api/v1/query' if backend == 'loki' else '/api/v1/query',
                                      {"query": query, "time": window['end_utc']})
            sources.append(source)
            rows.append({**window, "value": self._scalar(raw), "query": query, "warnings": raw.get('warnings', [])})
        first = rows[0]['value']
        for row in rows:
            row['change_from_first'] = row['value'] - first if row['value'] is not None and first is not None else None
            row['ratio_to_first'] = row['value'] / first if row['value'] is not None and first not in (None, 0) else None
        return self._result({"statistic": kind, "windows": rows, "partial": False,
                             "note": "Backend population aggregates over (start, end], not sampled logs/traces. "
                                     "null means no usable value, not zero or health. Counter increases/rates are extrapolated estimates. "
                                     "Comparison windows are chosen by the caller; [] summarizes the full observation interval."}, sources)

    def aggregate_logs(self, service, event="", filters=None, measure="", statistic="count", windows=None):
        if not isinstance(service, str) or not service:
            raise ValueError("Choose a service discovered from Loki")
        schema = getattr(self, '_log_schemas', {}).get(service)
        if schema is None:
            schema = self.discover_schema('logs', service)
        known = {field['parsed_field'] for field in schema.data['json_fields']}
        candidates = schema.data['event_examples']
        if event and event not in candidates:
            raise ValueError(f'Event {event!r} was not observed in {service} schema samples. Observed events: {candidates}. '
                             'Use discover_schema or native queries for rare events. Trace operation names need not equal log event names.')
        filters = list(filters or [])
        requested = {f['field'] for f in filters} | ({measure} if statistic != 'count' else set())
        if requested - known:
            raise ValueError(f'Fields {sorted(requested - known)} were not observed for {service}. Observed parsed fields: {sorted(known)}')
        if event:
            filters.append({"field": "event", "value": event})
        selected = matchers(filters)
        selector = '{job="hotel-reservation",service_name=' + json.dumps(service) + '}'
        pipeline = selector + ' | json | __error__=""' + ''.join(f' | {field}={value}' for field, value in selected)
        if statistic not in ("count", "sum", "mean"):
            raise ValueError("Choose count, sum, or mean")
        if statistic != 'count':
            identifier(measure)
            pipeline += f' | unwrap {measure} | __error__=""'
        def build(duration):
            if statistic == 'count':
                return f'sum(count_over_time({pipeline} [{duration}ms]))'
            if statistic == 'sum':
                return f'sum(sum_over_time({pipeline} [{duration}ms]))'
            # Group all numeric samples before averaging; never sum per-stream means.
            return f'avg_over_time({pipeline} [{duration}ms]) by ()'
        result = self._compare(windows or [], build, 'loki', statistic)
        result.sources = schema.sources + result.sources
        result.data.update(service=service, event=event, measure=measure, filters=filters,
                           units=log_units(measure, statistic),
                           note=result.data['note'] + ' Numeric sum/mean exclude missing or nonnumeric fields and parse errors; count counts matching valid JSON records.')
        result.data['comparison_fields'] = {'value': {'units': result.data['units'], 'quantity': statistic + ' ' + (measure or 'matching entries')}}
        return result

    def _metric_query(self, metric, filters, statistic, group_by=()):
        if statistic == 'duration_mean' and metric.endswith(('_sum', '_count')):
            metric = metric.rsplit('_', 1)[0]
        if not re.fullmatch(r"[a-zA-Z_:][a-zA-Z0-9_:]*", metric):
            raise ValueError("Provide an exact metric name (base name for duration_mean)")
        selected = matchers(filters or [])
        service = next((str(f['value']) for f in filters or [] if f['field'] == 'service_name'), '')
        schema = getattr(self, '_metric_schemas', {}).get((metric, service))
        if schema is None:
            schema = self.discover_schema('metrics', service, metric)
        known = schema.data['labels']
        unknown = sorted(({field for field, _ in selected} | set(group_by)) - set(known))
        if unknown:
            from monitoring import BackendError
            raise BackendError(f'Labels {unknown} are not in the sampled schema for {metric}. Observed labels: {list(known)}. '
                               'Use a different metric or log aggregation for these fields.',
                               {'backend': 'prometheus', 'validation_schema': schema.data, 'source_requests': schema.sources})
        labels = '{' + ','.join(f'{k}={v}' for k, v in selected) + '}' if selected else ''
        if statistic not in ('counter_increase', 'counter_rate', 'duration_mean', 'gauge_mean'):
            raise ValueError("Choose counter_increase, counter_rate, duration_mean, or gauge_mean")
        grouping = ' by (' + ','.join(group_by) + ')' if group_by else ''
        def build(duration):
            if statistic == 'duration_mean':
                return f'sum{grouping}(increase({metric}_sum{labels}[{duration}ms])) / sum{grouping}(increase({metric}_count{labels}[{duration}ms]))'
            if statistic == 'gauge_mean':
                return f'avg{grouping}(avg_over_time({metric}{labels}[{duration}ms]))'
            function = 'increase' if statistic == 'counter_increase' else 'rate'
            return f'sum{grouping}({function}({metric}{labels}[{duration}ms]))'
        return metric, schema, build

    def aggregate_metrics(self, metric, filters=None, statistic="counter_increase", windows=None):
        requested_metric = metric
        metric, schema, build = self._metric_query(metric, filters, statistic)
        result = self._compare(windows or [], build, 'prometheus', statistic)
        result.sources = schema.sources + result.sources
        result.data.update(metric=metric, requested_metric=requested_metric, filters=filters or [],
                           units=metric_units(metric, statistic),
                           note=result.data['note'] + ' Filters must be labels on this exact metric. Empty filters aggregate ALL services; do not attribute that result to a single service. Short windows need at least two scrapes.')
        result.data['comparison_fields'] = {'value': {'units': result.data['units'], 'quantity': statistic + ' ' + metric}}
        return result

    def summarize_timeseries(self, metric, filters, statistic, group_by, start_utc, end_utc, buckets=6, group_limit=6):
        lower, upper = self._window(start_utc, end_utc)
        if type(buckets) is not int or not 2 <= buckets <= 24:
            raise ValueError('Use 2-24 buckets')
        self._limit(group_limit, 12)
        if not isinstance(group_by, list) or len(group_by) > 2 or len(set(group_by)) != len(group_by):
            raise ValueError('Group by zero to two distinct observed label names')
        group_by = [identifier(name) for name in group_by]
        # Keep every bucket inside the requested interval. At most buckets-1 ms
        # at the end is excluded so query_range has a constant integer-ms step.
        lower_ms, upper_ms = (lower + 999999) // 1000000, upper // 1000000
        width = (upper_ms - lower_ms) // buckets
        if width < 1000:
            raise ValueError('Each bucket must span at least one second; use fewer buckets or a longer interval')
        metric, schema, build = self._metric_query(metric, filters, statistic, group_by)
        query = build(width)
        endpoints = [(lower_ms + width * (i + 1)) * 1000000 for i in range(buckets)]
        raw, source = self._fetch('prometheus', '/api/v1/query_range', {
            'query': query, 'start': utc(endpoints[0]), 'end': utc(endpoints[-1]),
            'step': f'{width}ms', 'limit': group_limit + 1, 'timeout': '15s'})
        if raw['data']['resultType'] != 'matrix':
            raise ValueError('Expected numerical range series')
        series = sorted(raw['data']['result'], key=lambda row: json.dumps(row['metric'], sort_keys=True))
        groups, rows = [], []
        for index, series_row in enumerate(series[:group_limit], 1):
            group = f'g{index}'
            groups.append({'id': group, 'labels': series_row['metric']})
            values = {round(float(stamp) * 1000): value for stamp, value in series_row.get('values', [])}
            for bucket, endpoint in enumerate(endpoints, 1):
                value = values.get(endpoint // 1000000)
                value = float(value) if value is not None else None
                rows.append({'label': f'{group}.b{bucket}', 'group': group,
                             'start_utc': utc(endpoint - width * 1000000), 'end_utc': utc(endpoint),
                             'value': value if value is not None and math.isfinite(value) else None,
                             'warnings': raw.get('warnings', [])})
        page, partial = self._take(rows, len(rows), source)
        return self._result({'metric': metric, 'statistic': statistic, 'filters': filters, 'group_by': group_by,
                             'comparison_fields': {'value': {'units': metric_units(metric, statistic),
                                                             'quantity': statistic + ' ' + metric}},
                             'groups': groups, 'windows': page, 'partial': partial or len(series) > group_limit,
                             'bucket_seconds': width / 1000, 'query': query,
                             'requested_start_utc': start_utc, 'requested_end_utc': end_utc,
                             'covered_start_utc': utc(lower_ms * 1000000), 'covered_end_utc': utc(endpoints[-1]),
                             'warnings': raw.get('warnings', []),
                             'note': 'Population measurements over consecutive (start, end] buckets. Group IDs refer to labels above. '
                                     'null is unknown, not zero or health. No groups means no usable series. '
                                     'Counter results require at least two scrapes per bucket and are extrapolated estimates; '
                                     'duration_mean is sum increase/count increase in native duration units. '
                                     'gauge_mean averages samples within each series, then equally weights series; it is not a population-weighted mean. '
                                     'Requested boundaries are rounded inward to integer milliseconds; the final covered boundary can omit fewer than buckets milliseconds. '
                                     'Narrow filters/grouping or reduce buckets if partial. Buckets do not imply experiment phases or causal significance.'},
                            schema.sources + [source])
