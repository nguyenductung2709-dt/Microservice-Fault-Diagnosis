import copy
import io
import json
import unittest
from unittest.mock import patch

from incident import Incident
from monitoring import Monitoring, QueryResult
from report import Diagnosis, DependencyScope
from test_agent import FakeModel, call, message
import test_agent as harness
from agent import diagnose


SCOPE = dict(service='profile', dependency='mongodb-profile', operation='mongo_profile',
             parent_rpc_service='profile.Profile', parent_rpc_method='GetProfiles')
START, END = '1970-01-01T00:00:00Z', '1970-01-01T00:02:00Z'


def population(ops, duration, requests):
    return {'status': 'success', 'data': {'resultType': 'vector', 'result': [
        {'metric': {'measurement': k}, 'value': [60, str(v)]}
        for k, v in [('operations', ops), ('duration_seconds', duration), ('requests', requests)]]}}


def evidence():
    return {'tool': 'compare_dependency', 'status': 'ok', 'scope': SCOPE, 'windows': [
        dict(label='early', start_utc=START, end_utc='1970-01-01T00:00:40Z', adequate_coverage=True,
             operation_count=100, request_count=1200, duration_per_operation_ms=22, operations_per_request=1/12),
        dict(label='middle', start_utc='1970-01-01T00:00:40Z', end_utc='1970-01-01T00:01:20Z', adequate_coverage=True,
             operation_count=1200, request_count=1200, duration_per_operation_ms=22, operations_per_request=1)]}


def draft(kind='operation_latency'):
    return Diagnosis(classification='degraded', summary='Requests slowed', mechanism='A dependency changed',
                     mechanism_type=kind, confidence='high', localized_service='profile', dependency_scope=DependencyScope(**SCOPE),
                     dependency_evidence_query_id='query:1', baseline_window='early', comparison_window='middle',
                     affected_requests=['/hotels'], claims=[dict(kind='inference', text='A cause', query_ids=['query:1'])],
                     alternatives=[], limitations=[])


class DependencyTests(unittest.TestCase):
    def test_same_operation_and_parent_population_are_compared(self):
        m = Monitoring(Incident('Slow', START, END))
        with patch('urllib.request.urlopen', side_effect=[io.BytesIO(json.dumps(population(*v)).encode())
                    for v in [(100, 2.2, 1200), (1200, 26.4, 1200), (100, 2.2, 1200)]]):
            result = m.compare_dependency(**SCOPE, windows=[])
        rows = result.data['windows']
        self.assertAlmostEqual(rows[1]['work_ratio_to_first'], 12)
        self.assertAlmostEqual(rows[1]['duration_ratio_to_first'], 1)
        self.assertTrue(all(r['adequate_coverage'] for r in rows))
        self.assertEqual(len(result.sources), 3)
        self.assertIn('parent_rpc_method="GetProfiles"', rows[0]['query'])
        self.assertIn('rpc_method="GetProfiles"', rows[0]['query'])

    def test_absent_operations_are_unknown_not_fast_reads(self):
        m = Monitoring(Incident('Slow', START, END))
        missing = {'data': {'resultType': 'vector', 'result': []}}
        with patch('urllib.request.urlopen', side_effect=lambda *a, **k: io.BytesIO(json.dumps(missing).encode())):
            result = m.compare_dependency(**SCOPE, windows=[])
        self.assertTrue(all(r['duration_per_operation_ms'] is None and not r['adequate_coverage'] for r in result.data['windows']))

    def test_same_duration_with_more_work_rejects_slow_read_claim(self):
        self.assertIn('duration ratio', draft().measurement_problem({'query:1': evidence()}))
        self.assertIsNone(draft('work_amplification').measurement_problem({'query:1': evidence()}))

    def test_slower_reads_without_more_work_rejects_amplification_claim(self):
        data = evidence()
        data['windows'][1].update(duration_per_operation_ms=200, operations_per_request=1/12)
        self.assertIsNone(draft('operation_latency').measurement_problem({'query:1': data}))
        self.assertIn('operations/request', draft('work_amplification').measurement_problem({'query:1': data}))

    def test_scopes_coverage_and_chronology_cannot_be_mixed(self):
        for mutate in (lambda d: d['scope'].update(operation='other'),
                       lambda d: d['windows'][1].update(adequate_coverage=False),
                       lambda d: d['windows'][1].update(start_utc=START)):
            data = copy.deepcopy(evidence())
            mutate(data)
            self.assertIsNotNone(draft('work_amplification').measurement_problem({'query:1': data}))

    def test_native_rpc_latency_alone_cannot_substitute_for_per_operation_work(self):
        self.assertIn('Missing compare_dependency', draft().measurement_problem({'query:1': {'tool': 'aggregate_metrics', 'status': 'ok'}}))

    def test_unresolved_report_removes_unsupported_cause_and_preserves_detection(self):
        report = draft()
        report.leave_unresolved('Missing paired population data')
        self.assertEqual(report.classification, 'degraded')
        self.assertEqual(report.mechanism_type, 'unresolved')
        self.assertEqual(report.claims[0].kind, 'limitation')
        self.assertEqual(report.claims[0].query_ids, ['query:1'])


class CheckpointTests(unittest.TestCase):
    setUp = harness.AgentTests.setUp
    def test_missing_evidence_triggers_measurement_within_shared_budget(self):
        data = evidence()
        report_args = dict(classification='degraded', mechanism='Slower reads', mechanism_type='operation_latency',
                           dependency_scope=SCOPE, dependency_evidence_query_id='', baseline_window='early', comparison_window='middle')
        corrected = {**report_args, 'mechanism':'More work per request', 'mechanism_type':'work_amplification',
                     'dependency_evidence_query_id':'query:2', 'localized_service':'frontend'}
        reasoning = harness.ResponseReasoningItem(type='reasoning', id='causal-reasoning', summary=[], encrypted_content='state-before-checkpoint')
        client = FakeModel([[reasoning, *call()], message('Draft [query:1]', **report_args),
                            call('compare_dependency', **SCOPE, windows=[]), message('Measured [query:2]', **corrected)])
        with patch.object(self.monitoring, 'compare_dependency', return_value=QueryResult(data, [])):
            diagnose(self.monitoring, self.output, model=client, tracing=False, max_turns=5)
        result = json.loads((self.output / 'diagnosis.json').read_text())
        self.assertEqual(result['mechanism_type'], 'work_amplification')
        self.assertEqual(result['localized_service'], 'profile')
        self.assertEqual(client.choices[2], 'compare_dependency')
        self.assertEqual(len(client.requests), 4)
        self.assertTrue(any(i.get('encrypted_content') == 'state-before-checkpoint' for i in client.requests[2]['input']))
        self.assertTrue(any(i.get('type') == 'function_call_output' for i in client.requests[2]['input']))
        self.assertEqual(json.loads((self.output / 'checkpoints.json').read_text())[0]['action'], 'request_measurement')

    def test_final_turn_keeps_detection_and_marks_unmeasured_cause_unresolved(self):
        client = FakeModel([call(), message('Draft [query:1]', classification='degraded', mechanism='Slower database',
                                           mechanism_type='operation_latency')])
        diagnose(self.monitoring, self.output, model=client, tracing=False, max_turns=2)
        result = json.loads((self.output / 'diagnosis.json').read_text())
        self.assertEqual(result['classification'], 'degraded')
        self.assertEqual(result['mechanism_type'], 'unresolved')
        self.assertEqual(len(client.requests), 2)


    def test_http_rpc_client_span_is_not_mistaken_for_instrumented_database_operation(self):
        from runtime import Investigation
        self.output.mkdir()
        audit = Investigation(self.monitoring, '', 12, self.output)
        audit.observe_dependencies({'spans': [
            dict(span_id='root', service='frontend', operation='HTTP GET /hotels', duration_ms=200, tags={}, parents=[]),
            dict(span_id='rpc', service='frontend', operation='profile.Profile/GetProfiles', duration_ms=195,
                 tags={'dependency.name': 'profile'}, parents=[{'spanID': 'root'}]),
            dict(span_id='server', service='profile', operation='profile.Profile/GetProfiles', duration_ms=190, tags={}, parents=[]),
            dict(span_id='db', service='profile', operation='mongo_profile', duration_ms=185,
                 tags={'dependency.name': 'mongodb-profile', 'db.system.name': 'mongodb'}, parents=[{'spanID': 'server'}])
        ]})
        self.assertEqual(audit.dependency_candidates, [SCOPE])
