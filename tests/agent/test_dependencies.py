import io
import json
import unittest
from unittest.mock import patch

from incident import Incident
from monitoring import Monitoring


SCOPE = dict(service='profile', dependency='mongodb-profile', operation='mongo_profile',
             parent_rpc_service='profile.Profile', parent_rpc_method='GetProfiles')
START, END = '1970-01-01T00:00:00Z', '1970-01-01T00:02:00Z'
WINDOWS = [dict(label='before', start_utc=START, end_utc='1970-01-01T00:00:40Z'),
           dict(label='during', start_utc='1970-01-01T00:00:40Z', end_utc='1970-01-01T00:01:20Z')]


def population(ops, duration, requests):
    return {'status': 'success', 'data': {'resultType': 'vector', 'result': [
        {'metric': {'measurement': k}, 'value': [60, str(v)]}
        for k, v in [('operations', ops), ('duration_seconds', duration), ('requests', requests)]]}}


def evidence():
    return {'tool': 'compare_dependency', 'status': 'ok', 'scope': SCOPE, 'windows': [
        dict(**WINDOWS[0], adequate_coverage=True, operation_count=100, request_count=1200,
             duration_per_operation_ms=22, operations_per_request=1/12),
        dict(**WINDOWS[1], adequate_coverage=True, operation_count=1200, request_count=1200,
             duration_per_operation_ms=22, operations_per_request=1)]}


class DependencyTests(unittest.TestCase):
    def monitoring(self):
        m = Monitoring(Incident('Slow', START, END))
        m._dependency_scopes = {'profile': {'rows': [SCOPE], 'sources': []}}
        return m

    def test_same_operation_and_parent_population_are_compared_when_selected(self):
        m = self.monitoring()
        with patch('urllib.request.urlopen', side_effect=[io.BytesIO(json.dumps(population(*v)).encode())
                    for v in [(100, 2.2, 1200), (1200, 26.4, 1200)]]):
            result = m.compare_dependency(**SCOPE, windows=WINDOWS)
        rows = result.data['windows']
        self.assertAlmostEqual(rows[1]['work_ratio_to_first'], 12)
        self.assertAlmostEqual(rows[1]['duration_ratio_to_first'], 1)
        self.assertTrue(all(r['adequate_coverage'] for r in rows))
        self.assertEqual(len(result.sources), 2)
        self.assertIn('parent_rpc_method="GetProfiles"', rows[0]['query'])
        self.assertIn('rpc_method="GetProfiles"', rows[0]['query'])

    def test_absent_operations_are_unknown_not_fast_reads(self):
        m = self.monitoring()
        missing = {'data': {'resultType': 'vector', 'result': []}}
        with patch('urllib.request.urlopen', side_effect=lambda *a, **k: io.BytesIO(json.dumps(missing).encode())):
            result = m.compare_dependency(**SCOPE, windows=[])
        self.assertTrue(all(r['duration_per_operation_ms'] is None and not r['adequate_coverage'] for r in result.data['windows']))

    def test_operations_starting_from_zero_are_a_known_zero_not_unknown(self):
        m = self.monitoring()
        requests_only = {'status': 'success', 'data': {'resultType': 'vector', 'result': [
            {'metric': {'measurement': 'requests'}, 'value': [40, '1200']}]}}
        replies = [requests_only, {'status': 'success', 'data': []}, population(6000, 130.0, 1200)]
        with patch('urllib.request.urlopen', side_effect=[io.BytesIO(json.dumps(r).encode()) for r in replies]) as request:
            result = m.compare_dependency(**SCOPE, windows=WINDOWS)
        before, during = result.data['windows']
        self.assertEqual((before['operations_per_request'], before['operations_inferred_zero'], before['adequate_coverage']), (0.0, True, True))
        self.assertIsNone(before['duration_per_operation_ms'])
        self.assertEqual(during['operations_per_request'], 5)
        self.assertFalse(during['operations_inferred_zero'])
        self.assertIn('/api/v1/series', request.call_args_list[1].args[0].full_url)

    def test_counted_zero_operations_are_adequate_for_work_per_request(self):
        m = self.monitoring()
        replies = [population(0, 0.0, 1200), population(6000, 130.0, 1200)]
        with patch('urllib.request.urlopen', side_effect=[io.BytesIO(json.dumps(r).encode()) for r in replies]):
            before, during = m.compare_dependency(**SCOPE, windows=WINDOWS).data['windows']
        self.assertEqual((before['operations_per_request'], before['adequate_coverage'], before['operations_inferred_zero']), (0.0, True, False))
        self.assertIsNone(before['duration_per_operation_ms'])
        self.assertEqual(during['operations_per_request'], 5)

    def test_a_series_present_in_the_window_without_an_increase_stays_unknown(self):
        m = self.monitoring()
        requests_only = {'status': 'success', 'data': {'resultType': 'vector', 'result': [
            {'metric': {'measurement': 'requests'}, 'value': [40, '1200']}]}}
        present = {'status': 'success', 'data': [{'__name__': 'dependency_operation_duration_seconds_count'}]}
        replies = [requests_only, present, population(100, 2.2, 1200)]
        with patch('urllib.request.urlopen', side_effect=[io.BytesIO(json.dumps(r).encode()) for r in replies]):
            before = m.compare_dependency(**SCOPE, windows=WINDOWS).data['windows'][0]
        self.assertIsNone(before['operations_per_request'])
        self.assertFalse(before['adequate_coverage'])

    def test_mistyped_parent_scope_fails_with_observed_scope_before_measurement(self):
        m = self.monitoring()
        with patch('urllib.request.urlopen') as request, self.assertRaisesRegex(ValueError, 'Copy a discovered scope'):
            m.compare_dependency(**{**SCOPE, 'parent_rpc_service': 'profile'}, windows=WINDOWS)
        request.assert_not_called()

    def test_scope_outside_partial_catalog_is_verified_with_an_exact_query(self):
        m = self.monitoring()
        m._dependency_scopes['profile'].update(rows=[], partial=True)
        payloads = [{'data': [{'service_name': 'profile'}]}, population(100, 2.2, 1200), population(1200, 26.4, 1200)]
        with patch('urllib.request.urlopen', side_effect=[io.BytesIO(json.dumps(p).encode()) for p in payloads]):
            result = m.compare_dependency(**SCOPE, windows=WINDOWS)
        self.assertTrue(all(row['adequate_coverage'] for row in result.data['windows']))
        self.assertEqual(len(result.sources), 3)
        self.assertIn('parent_rpc_service="profile.Profile"', result.sources[0]['parameters']['match[]'])

    def test_empty_local_catalog_exposes_other_services_without_claiming_global_absence(self):
        m = Monitoring(Incident('Slow', START, END))
        with patch('urllib.request.urlopen', side_effect=[io.BytesIO(json.dumps(payload).encode()) for payload in (
                {'data': []}, {'data': [{'service_name': 'inventory'}]})]):
            result = m.discover_dependencies('gateway', START, END)
        self.assertEqual(result.data['dependency_operations'], [])
        self.assertEqual(result.data['available_services'], ['inventory'])
        self.assertEqual(len(result.sources), 2)
