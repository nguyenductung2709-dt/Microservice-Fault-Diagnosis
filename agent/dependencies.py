"""Population measurements for the same dependency operation and parent RPC."""

import json
import math


SCOPE = ('service', 'dependency', 'operation', 'parent_rpc_service', 'parent_rpc_method')


class DependencyMeasurements:
    def discover_dependencies(self, service, start, end):
        self._window(start, end)
        selector = 'dependency_operation_duration_seconds_count' + (
            '{service_name=' + json.dumps(service) + '}' if service else '')
        raw, source = self._fetch('prometheus', '/api/v1/series',
                                  {'match[]': selector, 'start': start, 'end': end, 'limit': 101})
        unique = {}
        for row in raw['data']:
            scope = dict(zip(SCOPE, (row.get(name, '') for name in
                ('service_name', 'dependency_name', 'dependency_operation', 'parent_rpc_service', 'parent_rpc_method'))))
            if all(scope.values()):  # Startup operations have no parent request population.
                unique[tuple(scope.values())] = scope
        rows, partial = self._take(list(unique.values()), 50, source)
        return self._result({'dependency_operations': rows, 'partial': partial or len(raw['data']) >= 101,
                             'note': 'Exact observed operation/parent RPC combinations, not a fault diagnosis. '
                                     'Use a scope implicated by the request traces in compare_dependency.'}, [source])

    def compare_dependency(self, service, dependency, operation, parent_rpc_service, parent_rpc_method, windows=None):
        scope = dict(zip(SCOPE, (service, dependency, operation, parent_rpc_service, parent_rpc_method)))
        if not all(isinstance(v, str) and 0 < len(v) <= 200 for v in scope.values()):
            raise ValueError('Provide exact nonempty dependency and parent RPC scope from discover_schema(backend="dependencies")')
        op_labels = dict(zip(('service_name', 'dependency_name', 'dependency_operation', 'parent_rpc_service', 'parent_rpc_method'), scope.values()))
        request_labels = {'service_name': service, 'rpc_service': parent_rpc_service, 'rpc_method': parent_rpc_method}
        def selector(labels):
            return '{' + ','.join(k + '=' + json.dumps(v) for k, v in labels.items()) + '}'
        rows, sources = [], []
        for window in self._windows(windows or []):
            duration = str(window['duration_ms']) + 'ms'
            measures = {
                'operations': 'dependency_operation_duration_seconds_count' + selector(op_labels),
                'duration_seconds': 'dependency_operation_duration_seconds_sum' + selector(op_labels),
                'requests': 'rpc_server_call_count_total' + selector(request_labels),
            }
            # One instant vector holds three aligned population sums. Arithmetic
            # below retains the underlying counts, so inadequate coverage is visible.
            query = ' or '.join(f'label_replace(sum(increase({metric}[{duration}])), "measurement", "{kind}", "", "")'
                                for kind, metric in measures.items())
            raw, source = self._fetch('prometheus', '/api/v1/query', {'query': query, 'time': window['end_utc']})
            sources.append(source)
            values = {}
            for entry in raw['data']['result']:
                value = float(entry['value'][1])
                values[entry['metric']['measurement']] = value if math.isfinite(value) and value >= 0 else None
            ops, elapsed, requests = (values.get(key) for key in ('operations', 'duration_seconds', 'requests'))
            valid = (ops is not None and ops >= 5 and requests is not None and requests >= 10
                     and elapsed is not None and not raw.get('warnings'))
            rows.append({**window, 'operation_count': ops, 'request_count': requests,
                         'duration_per_operation_ms': elapsed / ops * 1000 if elapsed is not None and ops else None,
                         'operations_per_request': ops / requests if ops is not None and requests else None,
                         'adequate_coverage': valid, 'warnings': raw.get('warnings', []), 'query': query})
        first = rows[0]
        for row in rows:
            for field, name in [('duration_per_operation_ms', 'duration_ratio_to_first'), ('operations_per_request', 'work_ratio_to_first')]:
                row[name] = row[field] / first[field] if row[field] is not None and first[field] not in (None, 0) else None
        return self._result({'scope': scope, 'windows': rows, 'partial': False,
                             'note': 'All completed operation attempts, independent of trace sampling. Parent RPC and dependency counts '
                                     'share service/method/time filters; rates/increases are scrape-based estimates. Minimum coverage is '
                                     '5 operations and 10 parent requests per comparison window, not a statistical significance test. '
                                     'Compare operation latency AND operations per request. Requests with no matching dependency operation '
                                     'cannot establish duration per operation. Client operation duration includes database execution and network wait.'}, sources)
