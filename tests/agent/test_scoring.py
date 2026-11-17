import gzip
import json
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace

import baselines
from evaluate import score
from judge import judge
from scoring import first_service, localization, mechanism_family


START = 1_000_000_000
STEP = 10
BUCKETS = 36  # 6 minutes: baseline, incident and recovery of two minutes each


def cumulative(name, per_bucket, **labels):
    total, values = 0.0, []
    for i in range(BUCKETS + 1):
        values.append([START + i * STEP, str(total)])
        if i < BUCKETS:
            total += per_bucket(i)
    return {'metric': {'__name__': name, **labels}, 'values': values}


def incident(i):
    return 12 <= i < 24


def latency(name, service, ms, calls=100.0, **labels):
    """Count and sum series giving `ms(i)` mean latency per bucket."""
    return [cumulative(name + '_count', lambda i: calls, service_name=service, **labels),
            cumulative(name + '_sum', lambda i: calls * ms(i) / 1000, service_name=service, **labels)]


def case(directory, series):
    path = Path(directory) / 'case'
    (path / 'agent_input').mkdir(parents=True)
    (path / 'control').mkdir()
    (path / 'agent_input/incident.json').write_text(json.dumps({
        'symptom': 'Requests appeared slower.', 'start_utc': '2001-09-09T01:46:40+00:00', 'end_utc': '2001-09-09T01:52:40+00:00'}))
    with gzip.open(path / 'agent_input/metrics.json.gz', 'wt') as handle:
        json.dump({'response': {'data': {'result': series}}}, handle)
    return path


def system(rate_cache_ms, review_throttle, frontend_ms):
    flat = lambda value: (lambda i: value)
    return [*latency('http_server_request_duration_seconds', 'frontend', frontend_ms, http_response_status_code='200'),
            *latency('rpc_server_call_duration_seconds', 'rate', lambda i: 2 + rate_cache_ms(i), rpc_response_status_code='OK'),
            *latency('rpc_server_call_duration_seconds', 'profile', flat(3.0), rpc_response_status_code='OK'),
            *latency('dependency_operation_duration_seconds', 'rate', rate_cache_ms, service_name_override=None,
                     dependency_name='memcached-rate', parent_rpc_service='rate.Rate'),
            cumulative('cgroup_cpu_throttled_seconds_total', lambda i: review_throttle(i) * STEP, service_name='review'),
            cumulative('cgroup_cpu_usage_seconds_total', flat(.05 * STEP), service_name='rate')]


class ScoringTests(unittest.TestCase):
    def test_localization_uses_the_first_named_service_and_exact_components(self):
        self.assertEqual(localization('mongodb-profile', 'profile (mongodb-profile)'), (True, True))
        self.assertEqual(localization('mongodb-profile', 'profile'), (True, False))
        self.assertEqual(localization('mongodb-profile', 'frontend, caused by profile'), (False, False))
        self.assertEqual(localization('memcached-rate', 'The rate cache (memcached)'), (True, True))
        self.assertEqual(localization('geo', 'geo Nearby handler'), (True, True))
        self.assertFalse(localization('geo', 'search, which calls geo')[0])
        self.assertEqual(mechanism_family('extra_computation'), 'extra_computation')
        self.assertEqual(localization(None, 'review'), (None, None))
        self.assertEqual(first_service('mongodb-profile'), 'profile')
        self.assertIsNone(first_service('Not established'))

    def test_database_and_cache_link_latency_share_a_family(self):
        self.assertEqual(mechanism_family('database_latency'), mechanism_family('dependency_latency'))
        self.assertNotEqual(mechanism_family('cache_churn'), mechanism_family('dependency_latency'))


class BaselineTests(unittest.TestCase):
    def diagnose(self, rate_cache_ms, review_throttle, frontend_ms):
        with tempfile.TemporaryDirectory() as directory:
            return baselines.diagnose(case(directory, system(rate_cache_ms, review_throttle, frontend_ms)))

    def test_shift_detects_a_sustained_increase_without_phase_boundaries(self):
        change = baselines.shift([5.0] * 12 + [20.0] * 12 + [5.0] * 12)
        self.assertTrue(baselines.anomalous('latency', change))
        self.assertFalse(baselines.anomalous('latency', baselines.shift([5.0 + (i % 3) * .1 for i in range(36)])))
        self.assertIsNone(baselines.shift([1.0, None, None, 2.0]))

    def test_dependency_latency_fault_is_found_by_alerts_and_correlation(self):
        slow = lambda i: 45.0 if incident(i) else 1.0
        results = self.diagnose(slow, lambda i: 0.0, lambda i: 50.0 if incident(i) else 6.0)
        self.assertEqual({r['classification'] for r in results.values()}, {'degraded'})
        self.assertEqual(results['anomaly']['localized_service'], 'rate')
        self.assertEqual((results['alerts']['localized_service'], results['alerts']['mechanism_family']),
                         ('rate (memcached-rate)', 'dependency_latency'))
        self.assertEqual(results['correlation']['mechanism_family'], 'dependency_latency')

    def test_off_path_throttling_fools_alert_rules_but_not_symptom_based_detection(self):
        results = self.diagnose(lambda i: 1.0, lambda i: .5 if incident(i) else 0.0, lambda i: 6.0)
        self.assertEqual((results['alerts']['classification'], results['alerts']['localized_service']), ('degraded', 'review'))
        self.assertEqual(results['anomaly']['classification'], 'healthy')
        self.assertEqual(results['correlation']['classification'], 'healthy')

    def test_cpu_usage_alert_names_extra_computation(self):
        busy = lambda i: (.6 if incident(i) else .05) * STEP
        series = [*latency('http_server_request_duration_seconds', 'frontend', lambda i: 20.0 if incident(i) else 6.0, http_response_status_code='200'),
                  *latency('rpc_server_call_duration_seconds', 'geo', lambda i: 13.0 if incident(i) else 1.0, rpc_response_status_code='OK'),
                  cumulative('cgroup_cpu_usage_seconds_total', busy, service_name='geo')]
        with tempfile.TemporaryDirectory() as directory:
            results = baselines.diagnose(case(directory, series))
        self.assertEqual((results['alerts']['localized_service'], results['alerts']['mechanism_family']), ('geo', 'extra_computation'))
        self.assertEqual(results['correlation']['mechanism_family'], 'unknown')  # the new rule is for alert rules only


class MonitorScoreTests(unittest.TestCase):
    def test_monitor_answers_are_scored_against_component_and_mechanism_family(self):
        with tempfile.TemporaryDirectory() as directory:
            path = case(directory, [])
            (path / 'control/ground_truth.json').write_text(json.dumps({
                'scenario': 'rate-cache-latency', 'split': 'test', 'validation': {'passed': True},
                'expected_classification': 'degraded',
                'expected_diagnosis': {'component': 'memcached-rate', 'mechanism': 'dependency_latency', 'conclusion': 'x'}}))
            answer = {'classification': 'degraded', 'localized_service': 'rate (memcached-rate)', 'mechanism_family': 'dependency_latency'}
            row = score({'id': 'm', 'case': str(path), 'mode': 'monitor-alerts', 'answer': answer})
            self.assertEqual((row['split'], row['incident_correct'], row['localization_service_auto'],
                              row['localization_component_auto'], row['mechanism_effective']), ('test', True, True, True, True))
            row = score({'id': 'm', 'case': str(path), 'mode': 'monitor-anomaly', 'answer': {**answer, 'mechanism_family': 'unknown'}})
            self.assertFalse(row['mechanism_effective'])


class JudgeTests(unittest.TestCase):
    def test_judge_sends_only_the_answer_and_diagnosis_and_requires_a_boolean(self):
        calls = []

        class Responses:
            def __init__(self, text):
                self.text = text

            def create(self, **arguments):
                calls.append(arguments)
                return SimpleNamespace(output_text=self.text)
        report = {'classification': 'degraded', 'mechanism': 'Rate cache reads slowed.', 'claims': ['secret'], 'summary': 's'}
        client = SimpleNamespace(responses=Responses(json.dumps({'mechanism_correct': True, 'rationale': 'matches'})))
        result = judge(client, 'judge-model', {'mechanism': 'dependency_latency'}, report)
        self.assertTrue(result['mechanism_correct'])
        self.assertNotIn('secret', calls[0]['input'])
        self.assertTrue(calls[0]['text']['format']['strict'])
        client = SimpleNamespace(responses=Responses(json.dumps({'mechanism_correct': 'yes', 'rationale': ''})))
        with self.assertRaises(ValueError):
            judge(client, 'judge-model', {}, report)


if __name__ == '__main__':
    unittest.main()
