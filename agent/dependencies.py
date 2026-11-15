"""Population measurements for the same dependency operation and parent RPC."""

import hashlib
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
        for scope in rows:
            scope['scope_id'] = hashlib.sha256(json.dumps({k: scope[k] for k in SCOPE}, sort_keys=True).encode()).hexdigest()[:12]
        sources, available_services = [source], sorted({row['service'] for row in rows})
        if service and not rows:
            catalog, catalog_source = self._fetch('prometheus', '/api/v1/series', {
                'match[]': 'dependency_operation_duration_seconds_count', 'start': start, 'end': end, 'limit': 101})
            sources.append(catalog_source)
            available_services = sorted({row.get('service_name', '') for row in catalog['data']} - {''})
        if not hasattr(self, '_dependency_scopes'):
            self._dependency_scopes = {}
        partial = partial or len(raw['data']) >= 101
        self._dependency_scopes[service] = {'rows': rows, 'sources': sources, 'partial': partial}
        return self._result({'dependency_operations': rows, 'partial': partial,
                             'available_services': available_services,
                             'note': 'Exact observed operation/parent RPC combinations, not a fault diagnosis. '
                                     'Pass scope_id to compare_dependency; it resolves the exact operation and parent RPC filters. '
                                     'This catalog is limited to the selected service. An empty list does not rule out other services; '
                                     'available_services lists observed alternatives when the selected service has no scopes. Use one of those services or an empty service to discover scopes.'}, sources)

    def compare_dependency(self, service='', dependency='', operation='', parent_rpc_service='', parent_rpc_method='', windows=None, scope_id=''):
        if scope_id:
            catalogs = getattr(self, '_dependency_scopes', {})
            candidates = [row for catalog in catalogs.values() for row in catalog['rows'] if row.get('scope_id') == scope_id]
            if not candidates:
                self.discover_dependencies('', self.incident.start_utc, self.incident.end_utc)
                candidates = [row for row in self._dependency_scopes['']['rows'] if row.get('scope_id') == scope_id]
            if not candidates:
                raise ValueError('Unknown scope_id; use an ID returned by dependency discovery')
            service, dependency, operation, parent_rpc_service, parent_rpc_method = (candidates[0][k] for k in SCOPE)
        scope = dict(zip(SCOPE, (service, dependency, operation, parent_rpc_service, parent_rpc_method)))
        if not all(isinstance(v, str) and 0 < len(v) <= 200 for v in scope.values()):
            raise ValueError('Provide exact nonempty dependency and parent RPC scope from discover_schema(backend="dependencies")')
        selected_windows = self._windows(windows or [])
        observed = getattr(self, '_dependency_scopes', {}).get(service)
        if observed is None:
            self.discover_dependencies(service, self.incident.start_utc, self.incident.end_utc)
            observed = self._dependency_scopes[service]
        if not any(all(row.get(k) == v for k, v in scope.items()) for row in observed['rows']) and observed.get('partial'):
            # Absence from a sampled catalog is unknown. Check this exact
            # scope before rejecting a legitimate operation beyond the page.
            labels = dict(zip(('service_name', 'dependency_name', 'dependency_operation', 'parent_rpc_service', 'parent_rpc_method'), scope.values()))
            selector = 'dependency_operation_duration_seconds_count{' + ','.join(k + '=' + json.dumps(v) for k, v in labels.items()) + '}'
            exact, exact_source = self._fetch('prometheus', '/api/v1/series', {
                'match[]': selector, 'start': self.incident.start_utc, 'end': self.incident.end_utc, 'limit': 1})
            observed['sources'].append(exact_source)
            if exact['data']:
                observed['rows'].append(scope)
        if not any(all(row.get(k) == v for k, v in scope.items()) for row in observed['rows']):
            from monitoring import BackendError
            raise BackendError(f'This exact dependency/parent RPC scope was not observed for {service}. Copy a discovered scope verbatim: {observed["rows"][:8]}. '
                               'An empty local catalog does not imply that other services lack dependency metrics.',
                               {'backend': 'prometheus', 'validation_scope': scope, 'source_requests': observed['sources']})
        op_labels = dict(zip(('service_name', 'dependency_name', 'dependency_operation', 'parent_rpc_service', 'parent_rpc_method'), scope.values()))
        request_labels = {'service_name': service, 'rpc_service': parent_rpc_service, 'rpc_method': parent_rpc_method}
        def selector(labels):
            return '{' + ','.join(k + '=' + json.dumps(v) for k, v in labels.items()) + '}'
        rows, sources = [], list(observed['sources'])
        for window in selected_windows:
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
            inferred_zero = False
            if ops is None and requests is not None and requests >= 10 and not raw.get('warnings'):
                # The instrument creates this series at the first completed operation. With parent
                # requests measured and no sample of the series anywhere in the window, none completed.
                present, presence_source = self._fetch('prometheus', '/api/v1/series', {
                    'match[]': 'dependency_operation_duration_seconds_count' + selector(op_labels),
                    'start': window['start_utc'], 'end': window['end_utc'], 'limit': 1})
                sources.append(presence_source)
                if not present['data']:
                    ops, inferred_zero = 0.0, True
            # Zero completed operations, counted or inferred, is a known work level with enough parent
            # requests; duration per operation needs actual operations.
            valid = (requests is not None and requests >= 10 and not raw.get('warnings')
                     and (inferred_zero or ops == 0 or (ops is not None and ops >= 5 and elapsed is not None)))
            rows.append({**window, 'operation_count': ops, 'request_count': requests, 'operations_inferred_zero': inferred_zero,
                         'duration_per_operation_ms': elapsed / ops * 1000 if elapsed is not None and ops else None,
                         'operations_per_request': ops / requests if ops is not None and requests else None,
                         'adequate_coverage': valid, 'warnings': raw.get('warnings', []), 'query': query})
        first = rows[0]
        for row in rows:
            for field, name in [('duration_per_operation_ms', 'duration_ratio_to_first'), ('operations_per_request', 'work_ratio_to_first')]:
                row[name] = row[field] / first[field] if row[field] is not None and first[field] not in (None, 0) else None
        return self._result({'scope': scope, 'windows': rows, 'partial': False,
                             'comparison_fields': {'duration_per_operation_ms': {'units': 'milliseconds', 'quantity': 'mean duration per dependency operation'},
                                                   'operations_per_request': {'units': 'operations/request', 'quantity': 'completed dependency operations per incoming RPC'}},
                             'note': 'All completed operation attempts, independent of trace sampling. Parent RPC and dependency counts '
                                     'share service/method/time filters; rates/increases are scrape-based estimates. Minimum coverage is '
                                     '5 operations and 10 parent requests per comparison window, not a statistical significance test. '
                                     'Compare operation latency AND operations per request. Requests with no matching dependency operation '
                                     'cannot establish duration per operation. Client operation duration includes database execution and network wait. '
                                     'operations_inferred_zero means parent requests were measured but the operation series had no sample in that window: '
                                     'zero operations completed (the series appears at the first operation). A window with enough parent requests and zero '
                                     'operations, counted or inferred, is adequate for operations_per_request; duration per operation is then unknown.'}, sources)
