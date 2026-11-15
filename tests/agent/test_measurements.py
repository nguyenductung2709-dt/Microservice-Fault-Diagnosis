import io
import json
import re
import unittest
import urllib.parse
from unittest.mock import patch

from incident import Incident
from monitoring import Monitoring, QueryResult
from measurements import matchers


START, END = '1970-01-01T00:00:00Z', '1970-01-01T00:01:00Z'
WINDOWS = [dict(label=label, start_utc=f'1970-01-01T00:00:{start:02d}Z', end_utc=end)
           for label, start, end in [('a', 0, '1970-01-01T00:00:20Z'), ('b', 20, '1970-01-01T00:00:40Z'), ('c', 40, END)]]


def response(value):
    return io.BytesIO(json.dumps(value).encode())


def vector(value):
    return {'status': 'success', 'data': {'resultType': 'vector', 'result': [] if value is None else [
        {'metric': {}, 'value': [60, str(value)]}]}}


class MeasurementTests(unittest.TestCase):
    def setUp(self):
        self.monitoring = Monitoring(Incident('Slower requests', START, END))
        fields = ['event', 'http_route', 'duration_ms', 'cache_miss_hotel_count']
        schema = QueryResult({'json_fields': [{'parsed_field': f} for f in fields], 'event_examples': ['request.done']}, [])
        self.monitoring._log_schemas = {'frontend': schema, 'profile': schema}
        self.monitoring._metric_schemas = {('duration_seconds', 'profile'): QueryResult({'labels': {'service_name': ['profile']}}, [])}

    def test_log_schema_separates_indexed_labels_from_json_fields(self):
        logs = {'data': {'result': [{'stream': {'service_name': 'frontend'}, 'values': [
            ['1', json.dumps({'http.route': '/hotels', 'duration_ms': 12, 'event': 'request.done'})]]}]}}
        with patch('urllib.request.urlopen', side_effect=lambda req, **kw: response(
                {'data': ['job', 'service_name']} if '/labels?' in req.full_url else logs)):
            result = self.monitoring.discover_schema('logs', 'frontend', '', START, END)
        self.assertEqual(result.data['indexed_labels'], ['job', 'service_name'])
        route = next(f for f in result.data['json_fields'] if f['json_field'] == 'http.route')
        self.assertEqual(route['parsed_field'], 'http_route')
        self.assertNotIn('http_route', result.data['indexed_labels'])
        self.assertTrue(result.data['partial'])
        self.assertEqual(len(result.sources), 3)

    def test_metric_schema_uses_time_bounded_series_and_exact_labels(self):
        with patch('urllib.request.urlopen', return_value=response({'data': [
                {'__name__': 'latency_sum', 'method': 'GET'}, {'__name__': 'latency_sum', 'method': 'POST'}]})) as request:
            result = self.monitoring.discover_schema('metrics', '', 'latency_sum', START, END)
        self.assertEqual(result.data['labels'], {'method': ['GET', 'POST']})
        self.assertNotIn('http_route', result.data['labels'])
        params = urllib.parse.parse_qs(urllib.parse.urlsplit(request.call_args.args[0].full_url).query)
        self.assertEqual(params['match[]'], ['latency_sum'])
        self.assertEqual(params['end'], [END])

    def test_trace_operation_discovery_keeps_exact_backend_names(self):
        operations = [{'name': 'HTTP GET /hotels', 'spanKind': 'server'}]
        with patch('urllib.request.urlopen', return_value=response({'data': operations})):
            result = self.monitoring.discover_schema('traces', 'frontend', '', START, END)
        self.assertEqual(result.data['operations'], operations)

    def test_log_means_compare_all_three_windows_and_preserve_provenance(self):
        with patch('urllib.request.urlopen', side_effect=[response(vector(v)) for v in (4, 24, 5)]) as request:
            result = self.monitoring.aggregate_logs('frontend', 'request.done',
                [{'field': 'http_route', 'value': '/hotels'}], 'duration_ms', 'mean', WINDOWS)
        windows = result.data['windows']
        self.assertEqual([w['value'] for w in windows], [4, 24, 5])
        self.assertEqual(windows[1]['ratio_to_first'], 6)
        self.assertEqual(windows[-1]['end_utc'], '1970-01-01T00:01:00+00:00')
        self.assertEqual(len(result.sources), 3)
        for args in request.call_args_list:
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(args.args[0].full_url).query)['query'][0]
            selector, pipeline = query.split('}', 1)
            self.assertNotIn('http_route', selector)
            self.assertIn('http_route=', pipeline)
            self.assertIn('by ()', query)  # Group raw observations before averaging.
            self.assertNotIn('sum(avg_over_time', query)

    def test_empty_or_nonfinite_values_are_unknown_not_zero(self):
        with patch('urllib.request.urlopen', side_effect=[response(vector(v)) for v in (None, 'NaN', 0)]):
            result = self.monitoring.aggregate_logs('profile', '', [], 'duration_ms', 'mean', WINDOWS)
        self.assertEqual([r['value'] for r in result.data['windows']], [None, None, 0])
        self.assertIsNone(result.data['windows'][2]['ratio_to_first'])

    def test_all_windows_are_validated_before_any_backend_request(self):
        windows = [{'label': 'valid', 'start_utc': START, 'end_utc': END},
                   {'label': 'outside', 'start_utc': START, 'end_utc': '1970-01-02T00:00:00Z'}]
        with patch('urllib.request.urlopen') as request:
            with self.assertRaises(ValueError):
                self.monitoring.aggregate_logs('frontend', '', [], '', 'count', windows)
        request.assert_not_called()

    def test_structured_filters_escape_values_and_reject_query_injection_in_names(self):
        filters = [{'field': 'http_route', 'value': '/hotels"} | bad'}]
        with patch('urllib.request.urlopen', side_effect=lambda *a, **kw: response(vector(2))) as request:
            self.monitoring.aggregate_logs('frontend', '', filters, '', 'count', [])
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(request.call_args.args[0].full_url).query)['query'][0]
        self.assertIn(json.dumps(filters[0]['value']), query)
        with self.assertRaises(ValueError):
            matchers([{'field': 'bad} | unwrap x', 'value': 'x'}])
        with self.assertRaises(ValueError):
            matchers([{'field': 'event', 'value': 'a'}, {'field': 'event', 'value': 'b'}])

    def test_metric_counter_duration_mean_is_weighted_by_observation_count(self):
        with patch('urllib.request.urlopen', side_effect=lambda *a, **kw: response(vector(.02))) as request:
            result = self.monitoring.aggregate_metrics('duration_seconds', [{'field': 'service_name', 'value': 'profile'}],
                                                       'duration_mean', [])
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(request.call_args.args[0].full_url).query)['query'][0]
        self.assertIn('duration_seconds_sum', query)
        self.assertIn('duration_seconds_count', query)
        self.assertIn(' / ', query)
        self.assertEqual(result.data['windows'][0]['value'], .02)

    def test_fractional_boundaries_are_rounded_inward_without_expanding_query(self):
        windows = [{'label': 'subms', 'start_utc': '1970-01-01T00:00:00.000001Z',
                    'end_utc': '1970-01-01T00:00:59.999999Z'}]
        with patch('urllib.request.urlopen', side_effect=lambda *a, **kw: response(vector(2))):
            result = self.monitoring.aggregate_logs('profile', '', [], '', 'count', windows)
        window = result.data['windows'][0]
        self.assertEqual(window['start_utc'], '1970-01-01T00:00:00.001000+00:00')
        self.assertEqual(window['end_utc'], '1970-01-01T00:00:59.999000+00:00')
        self.assertEqual(window['requested_start_utc'], windows[0]['start_utc'])


    def test_trace_operation_names_cannot_silently_be_used_as_log_events(self):
        with patch('urllib.request.urlopen') as request, self.assertRaisesRegex(ValueError, 'Observed events'):
            self.monitoring.aggregate_logs('profile', 'HTTP GET /hotels', [], 'duration_ms', 'mean', WINDOWS)
        request.assert_not_called()


    def test_duration_family_member_is_normalized_instead_of_querying_count_sum(self):
        with patch('urllib.request.urlopen', side_effect=lambda *a, **kw: response(vector(.02))):
            result = self.monitoring.aggregate_metrics('duration_seconds_count', [{'field': 'service_name', 'value': 'profile'}],
                                                       'duration_mean', [])
        self.assertEqual(result.data['metric'], 'duration_seconds')
        self.assertNotIn('count_sum', result.data['windows'][0]['query'])

    def test_label_not_on_metric_is_reported_before_silent_empty_aggregation(self):
        with patch('urllib.request.urlopen') as request, self.assertRaisesRegex(ValueError, 'Observed labels'):
            self.monitoring.aggregate_metrics('duration_seconds', [{'field': 'service_name', 'value': 'profile'},
                                                                  {'field': 'http_route', 'value': '/hotels'}], 'duration_mean', [])
        request.assert_not_called()


    def test_default_window_summarizes_whole_observation_without_assuming_incident_timing(self):
        result = self.monitoring._windows([])
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]['label'], 'observation')
        self.assertEqual(result[0]['duration_ms'], 60000)

    @staticmethod
    def distribution_backend(values, group_by=''):
        """Answer each distribution query from {field: {group: value}} and record query times."""
        calls = []
        def answer(request, timeout=None):
            params = urllib.parse.parse_qs(urllib.parse.urlsplit(request.full_url).query)
            query = params['query'][0]
            calls.append((query, params['time'][0]))
            field = ('p95' if 'quantile_over_time(0.95' in query else 'p99' if 'quantile_over_time(0.99' in query
                     else 'mean' if 'avg_over_time' in query else 'slow_count' if re.search(r'duration_ms>(?!=)', query) else 'sample_count')
            result = [{'metric': {group_by: key} if group_by else {}, 'value': [0, str(value)]}
                      for key, value in values[field].items()]
            return response({'status': 'success', 'data': {'resultType': 'vector', 'result': result}})
        return answer, calls

    def test_distribution_default_windows_are_six_contiguous_buckets(self):
        answer, calls = self.distribution_backend({f: {'': 1} for f in ('sample_count', 'slow_count', 'mean', 'p95', 'p99')})
        with patch('urllib.request.urlopen', side_effect=answer):
            result = self.monitoring.compare_log_distribution('frontend', '', [], 'duration_ms', 100, [])
        windows = result.data['windows']
        self.assertEqual([w['label'] for w in windows], [f'b{i}' for i in range(1, 7)])
        self.assertEqual(windows[0]['start_utc'], '1970-01-01T00:00:00+00:00')
        self.assertEqual(windows[-1]['end_utc'], '1970-01-01T00:01:00+00:00')
        self.assertTrue(all(a['end_utc'] == b['start_utc'] for a, b in zip(windows, windows[1:])))
        self.assertEqual({w['duration_ms'] for w in windows}, {10000})
        self.assertEqual(len(calls), 30)  # five statistics per bucket, evaluated at the bucket end
        self.assertEqual(sorted({t for _, t in calls}), sorted(w['end_utc'] for w in windows))

    def test_distribution_default_windows_shrink_for_short_observations(self):
        answer, _ = self.distribution_backend({f: {'': 1} for f in ('sample_count', 'slow_count', 'mean', 'p95', 'p99')})
        short = Monitoring(Incident('Slower requests', START, '1970-01-01T00:00:03.500Z'))
        short._log_schemas = self.monitoring._log_schemas
        with patch('urllib.request.urlopen', side_effect=answer):
            windows = short.compare_log_distribution('frontend', '', [], 'duration_ms', 100, []).data['windows']
        self.assertEqual(len(windows), 3)
        self.assertEqual(windows[-1]['end_utc'], '1970-01-01T00:00:03.500000+00:00')
        tiny = Monitoring(Incident('Slower requests', START, '1970-01-01T00:00:00.500Z'))
        tiny._log_schemas = self.monitoring._log_schemas
        with patch('urllib.request.urlopen') as request, self.assertRaisesRegex(ValueError, 'at least one second'):
            tiny.compare_log_distribution('frontend', '', [], 'duration_ms', 100, [])
        request.assert_not_called()

    def test_grouped_distribution_separates_composition_from_within_group_latency(self):
        values = {'sample_count': {'/hotels': 300, '/restaurants': 100}, 'slow_count': {'/hotels': 30},
                  'mean': {'/hotels': 20, '/restaurants': 4}, 'p95': {'/hotels': 50, '/restaurants': 9},
                  'p99': {'/hotels': 80, '/restaurants': 12}}
        answer, calls = self.distribution_backend(values, 'http_route')
        with patch('urllib.request.urlopen', side_effect=answer):
            result = self.monitoring.compare_log_distribution('frontend', 'request.done', [], 'duration_ms', 40, WINDOWS[:1], 'http_route')
        rows = {r['label']: r for r in result.data['windows']}
        hotels, restaurants, combined = rows['g1.a'], rows['g2.a'], rows['all.a']
        self.assertEqual((hotels['traffic_share'], restaurants['traffic_share']), (.75, .25))
        self.assertEqual(combined['sample_count'], 400)
        self.assertEqual(combined['mean'], 16)  # (300*20 + 100*4) / 400, not the unweighted 12
        self.assertIsNone(combined['p95'])  # group quantiles are never averaged
        self.assertEqual(restaurants['slow_count'], 0.0)  # empty numerator with a measured denominator
        self.assertEqual(combined['slow_fraction'], 30 / 400)
        self.assertEqual(result.data['groups'][1], {'id': 'g1', 'labels': {'http_route': '/hotels'}})
        self.assertTrue(all('by (http_route)' in query for query, _ in calls))

    def test_distribution_reports_each_groups_variation_across_windows(self):
        means = iter([5, 6, 4, 9, 5, 5])
        def answer(request, timeout=None):
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(request.full_url).query)['query'][0]
            value = next(means) if 'avg_over_time' in query else 7 if 'quantile' in query else 200 if 'count_over_time' in query and not re.search(r'duration_ms>(?!=)', query) else 0
            return response({'status': 'success', 'data': {'resultType': 'vector', 'result': [{'metric': {}, 'value': [0, str(value)]}]}})
        with patch('urllib.request.urlopen', side_effect=answer):
            result = self.monitoring.compare_log_distribution('frontend', '', [], 'duration_ms', 100, [])
        self.assertEqual(result.data['window_variation']['all']['mean'], {'min': 4.0, 'median': 5.0, 'max': 9.0})

