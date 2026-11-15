"""Observable evidence contracts and numerical comparisons, without fault labels."""

import math
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field
from incident import unix_ns


Quantity = Literal['count', 'rate', 'gauge_mean', 'duration_per_request', 'duration_per_operation',
                   'duration_per_observation', 'duration_per_event', 'operations_per_request',
                   'field_mean', 'field_sum', 'quantile', 'fraction', 'native_value', 'diagnostic_event',
                   'self_duration_per_operation']


def metric_units(metric, statistic):
    base = metric.removesuffix('_total')
    unit = next((name for name in ('nanoseconds', 'microseconds', 'milliseconds', 'seconds', 'bytes', 'cores')
                 if base.endswith('_' + name)), 'native metric units')
    return unit + '/second' if statistic == 'counter_rate' else unit



def log_units(measure, statistic):
    if statistic == "count":
        return "entries"
    return "milliseconds" if measure.endswith("_ms") else "seconds" if measure.endswith("_seconds") else "units of " + measure


class PopulationFilter(BaseModel):
    model_config = ConfigDict(extra='forbid')
    field: str
    value: str


class MeasurementWindow(BaseModel):
    model_config = ConfigDict(extra='forbid')
    start_utc: str
    end_utc: str


class MeasurementPlan(BaseModel):
    model_config = ConfigDict(extra='forbid')
    entity: str = Field(description='Exact metric name, dependency metric, or service/event/measure for log aggregates.')
    quantity: Quantity = Field(description='Quantity being tested: copy the evidence field quantity, not a cause name.')
    units: str = Field(description='Native units, before any display conversion.')
    population: list[PopulationFilter] = Field(description='Exact filters/scope selecting this population.')
    windows: list[MeasurementWindow] = Field(min_length=1, description='Intervals this measurement should cover. An observation interval can cover several comparison buckets.')


def describe_evidence(name, arguments, data):
    """Derive provenance from executed tools, never from the model's intent."""
    if 'error' in data:
        return {'kind': 'error', 'fields': {}, 'note': 'A failed query is unknown evidence.'}
    if (name == 'discover_schema' or any(k in data for k in ('metric_names', 'service_names', 'label_names'))):
        return {'kind': 'discovery', 'fields': {}, 'note': 'Catalog/schema evidence cannot establish a causal change.'}
    if name in ('find_traces', 'get_trace') or 'entries' in data:
        return {'kind': 'sample', 'fields': {}, 'sample_type': 'trace' if name in ('find_traces', 'get_trace') else 'log',
                'note': 'Examples and paths, not population frequency or per-operation change.'}
    population = arguments.get('filters', data.get('filters', []))
    entity, quantities, units = data.get('metric', arguments.get('metric', arguments.get('query', ''))), {}, {}
    if name == 'compare_dependency':
        entity = 'dependency_operation_duration_seconds'
        names = {'service':'service_name','dependency':'dependency_name','operation':'dependency_operation'}
        population = [{'field': names.get(k,k), 'value': v} for k, v in data.get('scope', {}).items()]
        quantities = {'duration_per_operation_ms': 'duration_per_operation', 'operations_per_request': 'operations_per_request'}
        units = {'duration_per_operation_ms': 'milliseconds', 'operations_per_request': 'operations/request'}
    elif name == 'compare_trace_paths':
        entity = 'trace_paths/' + arguments.get('service', '') + ('/' + arguments['operation'] if arguments.get('operation') else '')
        population = []
        quantities = {f: v['quantity'] for f, v in data.get('comparison_fields', {}).items()}
    elif name == 'compare_log_distribution':
        entity = '/'.join((arguments['service'], arguments['event'] or '*', arguments['measure']))
        quantities = {'mean':'field_mean','p95':'quantile','p99':'quantile','sample_count':'count','slow_count':'count','slow_fraction':'fraction','traffic_share':'fraction'}
    elif name == 'aggregate_logs':
        entity = '/'.join((data.get('service', arguments.get('service', '')), data.get('event', arguments.get('event', '')) or '*', data.get('measure', arguments.get('measure', '')) or 'entries'))
        quantities = {'value': {'count': 'count', 'sum': 'field_sum', 'mean': 'field_mean'}.get(data.get('statistic', arguments.get('statistic')), 'unknown')}
        if data.get('statistic', arguments.get('statistic')) == 'mean' and arguments.get('measure', data.get('measure', '')).endswith(('_ms', '_seconds')):
            quantities['value'] = 'duration_per_event'
    elif name in ('aggregate_metrics', 'summarize_timeseries'):
        statistic = data.get('statistic', arguments.get('statistic'))
        if statistic == 'duration_mean' and entity.endswith(('_sum', '_count')):
            entity = entity.rsplit('_', 1)[0]
        quantity = {'counter_increase': 'count', 'counter_rate': 'rate', 'gauge_mean': 'gauge_mean'}.get(statistic, 'duration_per_observation')
        if statistic == 'duration_mean':
            # Instrumentation semantics, not experiment or cause categories.
            quantity = {'dependency_operation_duration_seconds': 'duration_per_operation',
                        'http_server_request_duration_seconds': 'duration_per_request',
                        'rpc_server_call_duration_seconds': 'duration_per_request'}.get(entity, quantity)
        quantities = {'value': quantity}
    elif 'series' in data:
        quantities = {'value': 'native_value'}
        if len(data['series']) == 1:
            population = [{'field': k, 'value': str(v)} for k, v in data['series'][0].get('labels', {}).items() if k != '__name__']
    fields = {field: {'entity': entity, 'quantity': quantity,
                       'units': units.get(field, data.get('comparison_fields', {}).get(field, {}).get('units', data.get('units', 'native query units'))),
                       'population': sorted(population, key=lambda f: (f['field'], str(f['value'])))}
              for field, quantity in quantities.items()}
    return {'kind': 'population' if 'windows' in data else 'numeric_series', 'fields': fields, 'groups': data.get('groups', []),
            'note': 'Scope and units describe the measurement, not proof that it caused the incident. For grouped comparisons, include the selected group labels in the population.'}


def planned_measurements(name, arguments, incident):
    """Resolve the requested quantities before execution, without extra LLM work."""
    if name not in ('aggregate_metrics', 'aggregate_logs', 'summarize_timeseries', 'compare_dependency', 'query_metrics', 'query_logs'):
        return []
    if name in ('query_metrics', 'query_logs') and not arguments.get('query'):
        return []
    stub = {'windows': []} if name not in ('query_metrics', 'query_logs') else {'series': []}
    if name == 'compare_dependency':
        stub['scope'] = {k: arguments[k] for k in ('service', 'dependency', 'operation', 'parent_rpc_service', 'parent_rpc_method') if k in arguments}
    elif name == 'aggregate_logs':
        stub['units'] = log_units(arguments.get('measure', ''), arguments.get('statistic', 'count'))
    elif name in ('aggregate_metrics', 'summarize_timeseries'):
        metric = arguments['metric']
        if arguments.get('statistic') == 'duration_mean' and metric.endswith(('_sum', '_count')):
            metric = metric.rsplit('_', 1)[0]
        stub['units'] = metric_units(metric, arguments.get('statistic'))
    descriptor = describe_evidence(name, arguments, stub)
    windows = arguments.get('windows') or [{'start_utc': arguments.get('start_utc', incident.start_utc),
                                          'end_utc': arguments.get('end_utc', incident.end_utc)}]
    intervals = [MeasurementWindow(start_utc=w['start_utc'], end_utc=w['end_utc']) for w in windows]
    return [MeasurementPlan(**field, windows=intervals) for field in descriptor['fields'].values()]


def measurement_problem(plan, descriptor, field, windows):
    actual = descriptor.get('fields', {}).get(field)
    if not actual:
        return 'This source does not measure the declared numerical field.'
    for key in ('entity', 'quantity', 'units'):
        if getattr(plan, key) != actual[key]:
            return f'Measurement {key} mismatch: declared {getattr(plan, key)!r}, actual {actual[key]!r}. Request duration is not operation duration; use the actual source quantity.'
    expected = sorted((f.field, f.value) for f in plan.population)
    observed = sorted((f['field'], str(f['value'])) for f in actual['population'])
    if expected != observed:
        return f'Measurement population mismatch: actual filters/scope are {actual["population"]}.'
    try:
        for window in windows:
            lower = unix_ns(window['start_utc']); upper = unix_ns(window['end_utc'])
            if not any(unix_ns(w.start_utc) <= lower < upper <= unix_ns(w.end_utc) for w in plan.windows):
                return 'Comparison windows are outside the declared measurement intervals.'
    except (ValueError, TypeError):
        return 'Use valid UTC timestamps in the measurement plan.'
    return None


def comparison_intervals(comparison, sources):
    source = sources[comparison.query_id]
    seen = set()
    while source.get('reused_query_id') and source['reused_query_id'] not in seen:
        seen.add(source['reused_query_id'])
        source = sources[source['reused_query_id']]
    if 'windows' in source:
        return [(unix_ns(row['start_utc']), unix_ns(row['end_utc']))
                for label in (comparison.baseline, comparison.compared)
                for row in source['windows'] if row['label'] == label]
    return [(unix_ns(stamp), unix_ns(stamp)) for stamp in (comparison.baseline, comparison.compared)]


def selected_descriptor(source, row, field):
    descriptor = source.get('evidence', {})
    group = next((g for g in descriptor.get('groups', []) if g['id'] == row.get('group')), None)
    if not group or field not in descriptor.get('fields', {}):
        return descriptor
    observed = descriptor['fields'][field]
    population = {f['field']: str(f['value']) for f in observed['population']}
    population.update({k: str(v) for k, v in group['labels'].items()})
    return {**descriptor, 'fields': {**descriptor['fields'], field: {**observed,
        'population': [{'field': k, 'value': v} for k, v in sorted(population.items())]}}}


class Comparison(BaseModel):
    measurement: MeasurementPlan | None = Field(default=None, description='Typed measurement contract. Required for numerical hypothesis assessments; copy the executed result evidence.fields metadata.')
    query_id: str
    field: Literal['value', 'duration_per_operation_ms', 'operations_per_request', 'mean', 'p95', 'p99', 'sample_count', 'slow_count', 'slow_fraction', 'traffic_share',
                   'calls_per_trace', 'mean_ms', 'p95_ms', 'self_ms'] = Field(
        description='Copy a key from the cited result comparison_fields. Most aggregates/summaries use value in their stated units. '
                    'compare_dependency returns duration_per_operation_ms and operations_per_request; compare_log_distribution returns mean, p95, p99, sample_count, slow_count, slow_fraction, traffic_share; compare_trace_paths returns calls_per_trace, mean_ms, p95_ms, self_ms. Do not rename a source field to match prose units.')
    baseline: str = Field(description='Window label or exact UTC sample timestamp from the cited result.')
    compared: str = Field(description='Later window label or exact UTC sample timestamp from the same result.')
    direction: Literal['increased', 'decreased', 'unchanged']
    relative_tolerance: float = Field(default=.1, ge=0, le=1,
        description='Explicit relative tolerance for unchanged only. Direction checks establish numerical change, not materiality or causality.')

    def problem(self, results):
        ref, seen = self.query_id, set()
        while ref in results and results[ref].get('reused_query_id') and ref not in seen:
            seen.add(ref)
            ref = results[ref]['reused_query_id']
        source = results.get(ref, {})
        if source.get('status') != 'ok' or source.get('partial'):
            return 'The numerical claim needs a successful, complete result.'
        if source.get('warnings'):
            return 'Resolve backend warnings before asserting this comparison.'
        available = source.get('comparison_fields')
        if available and self.field not in available:
            return f'Field {self.field!r} is not returned by this query. Copy one of comparison_fields={available}; keep its native units and convert only the displayed prose.'
        if self.field in ('duration_per_operation_ms', 'operations_per_request') and source.get('tool') != 'compare_dependency':
            return f'{self.field} requires population measurements of that quantity, not a trace sample or overall RPC duration.'
        if 'windows' in source:
            rows = source['windows']
            before = [row for row in rows if row['label'] == self.baseline]
            after = [row for row in rows if row['label'] == self.compared]
            if len(before) != 1 or len(after) != 1 or self.baseline == self.compared:
                return ('Select two distinct, unambiguous window labels from the cited result. '
                        f"Available labels: {[row['label'] for row in rows][:24]}")
            before, after = before[0], after[0]
            if unix_ns(before['end_utc']) > unix_ns(after['start_utc']):
                return 'Numerical comparison windows must be chronological and disjoint.'
            if before.get('warnings') or after.get('warnings'):
                return 'Resolve the backend warnings before asserting this numerical comparison.'
            if before.get('group') != after.get('group'):
                return 'Compare the same group across time; different groups do not establish a temporal change.'
            if self.field not in ('value', 'sample_count', 'slow_count') and not all(row.get('adequate_coverage') for row in (before, after)):
                return 'This comparison lacks sufficient population coverage for the asserted quantity.'
            values = [before.get(self.field), after.get(self.field)]
            if self.measurement:
                problem = measurement_problem(self.measurement, selected_descriptor(source, before, self.field), self.field, [before, after])
                if problem:
                    return problem
        elif self.field == 'value' and len(source.get('series', [])) == 1:
            samples = source['series'][0].get('samples', [])
            try:
                lower, upper = unix_ns(self.baseline), unix_ns(self.compared)
                if lower >= upper:
                    return 'Numerical sample comparisons must be chronological and distinct.'
                before = [v for stamp, v in samples if unix_ns(stamp) == lower]
                after = [v for stamp, v in samples if unix_ns(stamp) == upper]
            except ValueError:
                return 'Use exact UTC timestamps from the cited numerical series.'
            if len(before) != 1 or len(after) != 1:
                return 'Both timestamps must identify actual samples in the cited series.'
            values = [before[0], after[0]]
            if self.measurement:
                problem = measurement_problem(self.measurement, source.get('evidence', {}), self.field,
                    [{'start_utc': self.baseline, 'end_utc': self.compared}])
                if problem:
                    return problem
        else:
            return 'Use numerical aggregate windows or one unambiguous numerical time series for this comparison.'
        try:
            if any(v is None or isinstance(v, bool) for v in values):
                raise ValueError('Missing numeric value')
            before, after = map(float, values)
            if not all(math.isfinite(v) for v in (before, after)):
                raise ValueError('Nonfinite value')
        except (TypeError, ValueError):
            return 'Missing/nonfinite numerical values are unknown, not zero or evidence of no change.'
        if self.direction == 'increased' and not after > before:
            return f'The cited quantity did not increase ({before} -> {after}).'
        if self.direction == 'decreased' and not after < before:
            return f'The cited quantity did not decrease ({before} -> {after}).'
        if self.direction == 'unchanged' and abs(after - before) > self.relative_tolerance * abs(before):
            return f'The cited quantity changed beyond the declared tolerance ({before} -> {after}).'
        return None
