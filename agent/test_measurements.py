import io
import json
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
