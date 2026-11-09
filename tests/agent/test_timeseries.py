import copy
import gzip
import json
import unittest
from unittest.mock import patch

from incident import Incident, unix_ns
from monitoring import Monitoring, QueryResult
from report import Comparison
from agent import diagnose
from tests.agent import test_agent as harness


START, END = '1970-01-01T00:00:00Z', '1970-01-01T00:02:00Z'


def matrix(*series, warnings=None):
    return {'data': {'resultType': 'matrix', 'result': [
        {'metric': labels, 'values': [[20 * (i + 1), str(value)] for i, value in enumerate(values)]}
        for labels, values in series]}, 'warnings': warnings or []}


class TimeseriesTests(unittest.TestCase):
    def setUp(self):
        self.monitoring = Monitoring(Incident('Requests changed', START, END))
        self.schema = QueryResult({'labels': {'service_name': ['gateway'], 'route': ['/a', '/b']}}, [])
        self.discovery = patch.object(self.monitoring, 'discover_schema', return_value=self.schema).start()
        self.addCleanup(patch.stopall)

    def summarize(self, payload, **overrides):
        args = dict(metric='request_seconds', filters=[{'field': 'service_name', 'value': 'gateway'}],
                    statistic='duration_mean', group_by=['route'], start_utc=START, end_utc=END, buckets=6, group_limit=6)
        args.update(overrides)
        source = {'backend': 'prometheus', 'response': payload}
        with patch.object(self.monitoring, '_fetch', return_value=(payload, source)) as fetch:
            result = self.monitoring.summarize_timeseries(**args)
        return result, fetch

    def test_transient_spike_survives_when_both_halves_have_the_same_mean(self):
        result, fetch = self.summarize(matrix(({'route': '/a'}, [1, 1, 9, 9, 1, 1])))
        rows = result.data['windows']
        self.assertEqual([r['value'] for r in rows], [1, 1, 9, 9, 1, 1])
        self.assertEqual(sum(r['value'] for r in rows[:3]), sum(r['value'] for r in rows[3:]))
        args = fetch.call_args.args[2]
        self.assertEqual(args['start'], rows[0]['end_utc'])
        self.assertEqual(args['step'], '20000ms')
        self.assertIn('sum by (route)(increase(request_seconds_sum{service_name="gateway"}[20000ms])) / sum by (route)(increase(request_seconds_count', args['query'])
        self.assertEqual(result.sources[-1]['response']['data']['resultType'], 'matrix')
        self.assertEqual(result.data['comparison_fields']['value']['units'], 'seconds')

    def test_grouped_counts_preserve_a_change_in_composition(self):
        result, _ = self.summarize(matrix(({'route': '/b'}, [80, 80, 20, 20, 80, 80]),
                                         ({'route': '/a'}, [20, 20, 80, 80, 20, 20])),
                                   metric='requests_total', statistic='counter_increase')
        self.assertEqual(result.data['groups'], [{'id': 'g1', 'labels': {'route': '/a'}},
                                                {'id': 'g2', 'labels': {'route': '/b'}}])
        result.data.update(status='ok', tool='summarize_timeseries')
        assertion = Comparison(query_id='query:1', field='value', baseline='g1.b1', compared='g1.b3', direction='increased')
        self.assertIsNone(assertion.problem({'query:1': result.data}))
        assertion.compared = 'g2.b3'
        self.assertIn('same group', assertion.problem({'query:1': result.data}))

    def test_nonfinite_and_missing_buckets_remain_unknown(self):
        payload = matrix(({}, [0, 'NaN', 'Inf', 4, 5, 6]))
        del payload['data']['result'][0]['values'][3]
        result, _ = self.summarize(payload, group_by=[])
        self.assertEqual([r['value'] for r in result.data['windows']], [0, None, None, None, 5, 6])
        empty, _ = self.summarize(matrix(), group_by=[])
        self.assertEqual(empty.data['groups'], [])
        self.assertEqual(empty.data['windows'], [])

    def test_truncation_and_backend_warnings_cannot_support_a_comparison(self):
        payload = matrix(({'route': '/a'}, [1, 2, 3, 4, 5, 6]), ({'route': '/b'}, [1] * 6))
        for kwargs in ({'group_limit': 1}, {}):
            data = copy.deepcopy(payload)
            if not kwargs:
                data['warnings'] = ['a source failed']
            result, _ = self.summarize(data, **kwargs)
            assertion = Comparison(query_id='query:1', field='value', baseline='g1.b1', compared='g1.b2', direction='increased')
            self.assertIsNotNone(assertion.problem({'query:1': {'status': 'ok', **result.data}}))
        self.monitoring.max_chars = 1000
        result, _ = self.summarize(payload)
        self.assertTrue(result.data['partial'])

    def test_invalid_bounds_dimensions_and_bucket_counts_fail_before_querying(self):
        for override in ({'buckets': 0}, {'buckets': 25}, {'buckets': True}, {'group_limit': 0},
                         {'group_by': ['route', 'route']}, {'group_by': ['route) or evil']},
                         {'group_by': ['missing']}, {'end_utc': '1970-01-02T00:00:00Z'},
                         {'end_utc': '1970-01-01T00:00:01Z'}):
            with self.subTest(override=override), patch.object(self.monitoring, '_fetch') as fetch:
                with self.assertRaises(ValueError):
                    self.monitoring.summarize_timeseries(**{
                        'metric': 'requests_total', 'filters': [], 'statistic': 'counter_rate', 'group_by': [],
                        'start_utc': START, 'end_utc': END, 'buckets': 6, 'group_limit': 6, **override})
                fetch.assert_not_called()

    def test_fractional_query_boundaries_never_expand_the_observation(self):
        result, fetch = self.summarize(matrix(), start_utc='1970-01-01T00:00:00.000001Z',
                                       end_utc='1970-01-01T00:01:59.999999Z', buckets=7)
        data = result.data
        self.assertGreaterEqual(unix_ns(data['covered_start_utc']), unix_ns(data['requested_start_utc']))
        self.assertLessEqual(unix_ns(data['covered_end_utc']), unix_ns(data['requested_end_utc']))
        self.assertLess(unix_ns(data['requested_end_utc']) - unix_ns(data['covered_end_utc']), 8_000_000)
        params = fetch.call_args.args[2]
        width = int(params['step'][:-2]) * 1_000_000
        self.assertEqual(unix_ns(params['start']) - width, unix_ns(data['covered_start_utc']))

    def test_gauge_mean_is_explicitly_distinct_from_counter_rates(self):
        result, fetch = self.summarize(matrix(({}, [2] * 6)), statistic='gauge_mean', group_by=[])
        self.assertIn('avg(avg_over_time(request_seconds', fetch.call_args.args[2]['query'])
        self.assertIn('equally weights series', result.data['note'])


class TimeseriesRuntimeTests(unittest.TestCase):
    setUp = harness.AgentTests.setUp

    def test_optional_summary_tool_preserves_provenance_without_forcing_followup(self):
        args = dict(metric='requests_total', filters=[], statistic='counter_rate', group_by=[],
                    start_utc=self.context['start_utc'], end_utc=self.context['end_utc'], buckets=3, group_limit=1)
        result = QueryResult({'groups': [], 'windows': [], 'partial': False}, [{'backend': 'prometheus', 'response': {'data': []}}])
        client = harness.FakeModel([harness.call('summarize_timeseries', **args),
                                   harness.message('Coverage is missing [query:1]')])
        with patch.object(self.monitoring, 'summarize_timeseries', return_value=result) as query:
            diagnose(self.monitoring, self.output, model=client, tracing=False)
        query.assert_called_once_with(**args)
        self.assertEqual(client.choices, ['auto', 'auto'])
        with gzip.open(self.output / 'queries/query-0001.json.gz', 'rt') as handle:
            receipt = json.load(handle)
        self.assertEqual(receipt['source_requests'], result.sources)

    def test_native_ablation_excludes_summary_helper_and_retains_native_queries(self):
        client = harness.FakeModel([harness.call(), harness.message('Missing evidence [query:1]')])
        diagnose(self.monitoring, self.output, model=client, tracing=False, structured_queries=False)
        names = {tool.name for tool in client.requests[0]['tools']}
        self.assertNotIn('summarize_timeseries', names)
        self.assertNotIn('aggregate_metrics', names)
        self.assertIn('query_metrics', names)
