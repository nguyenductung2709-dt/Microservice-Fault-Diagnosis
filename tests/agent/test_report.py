import copy
import json
import unittest
from unittest.mock import patch

from agent import diagnose
from monitoring import QueryResult
from report import Comparison, Diagnosis
from tests.agent.test_dependencies import evidence
from tests.agent.test_agent import FakeModel, call, message
from tests.agent import test_agent as harness


CPU = {'tool': 'aggregate_metrics', 'status': 'ok', 'windows': [
    dict(label='before', start_utc='1970-01-01T00:00:00Z', end_utc='1970-01-01T00:00:20Z', value=.01),
    dict(label='during', start_utc='1970-01-01T00:00:20Z', end_utc='1970-01-01T00:00:40Z', value=.8)]}


def comparison(field='value', direction='increased', query_id='query:1'):
    return Comparison(query_id=query_id, field=field, baseline='before', compared='during', direction=direction)


def report(text='CPU throttling increased', **overrides):
    return {**dict(classification='degraded', summary='Requests slowed', mechanism='CPU quota contention in the frontend',
                   confidence='medium', localized_service='frontend', affected_requests=['/hotels'],
                   claims=[dict(kind='inference', text=text, query_ids=['query:1'], comparison=comparison().model_dump())],
                   alternatives=['Workload changed'], limitations=[]), **overrides}


class ComparisonTests(unittest.TestCase):
    def test_field_mismatch_returns_the_available_field_and_native_units(self):
        data = copy.deepcopy(CPU)
        data['comparison_fields'] = {'value': {'units': 'seconds', 'quantity': 'duration_mean dependency_seconds'}}
        problem = comparison('duration_per_operation_ms').problem({'query:1': data})
        self.assertIn('comparison_fields', problem)
        self.assertIn('seconds', problem)
        self.assertIsNone(comparison().problem({'query:1': data}))
    def test_check_depends_on_claimed_quantity_not_global_cause_category(self):
        data = {'query:1': evidence()}
        self.assertIn('did not increase', comparison('duration_per_operation_ms').problem(data))
        self.assertIsNone(comparison('operations_per_request').problem(data))
        self.assertIsNone(comparison('duration_per_operation_ms', 'unchanged').problem(data))

    def test_rpc_mean_does_not_establish_per_dependency_operation_time(self):
        self.assertIn('population', comparison('duration_per_operation_ms').problem({'query:1': CPU}))
        self.assertIsNone(comparison().problem({'query:1': CPU}))

    def test_coverage_and_overlapping_windows_are_checked_only_when_used(self):
        for change in (lambda d: d['windows'][1].update(adequate_coverage=False),
                       lambda d: d['windows'][1].update(start_utc='1970-01-01T00:00:00Z')):
            data = copy.deepcopy(evidence());change(data)
            self.assertIsNotNone(comparison('operations_per_request').problem({'query:1': data}))

    def test_native_numeric_series_supports_non_dependency_claims(self):
        result = {'tool': 'query_metrics', 'status': 'ok', 'partial': False,
                  'series': [{'labels': {'service_name': 'frontend'}, 'samples': [
                      ['1970-01-01T00:00:00Z', '.01'], ['1970-01-01T00:00:30Z', '.8']]}]}
        assertion = Comparison(query_id='query:1', field='value', baseline='1970-01-01T00:00:00Z',
                               compared='1970-01-01T00:00:30Z', direction='increased')
        self.assertIsNone(assertion.problem({'query:1': result}))
        result['series'] *= 2
        self.assertIn('unambiguous', assertion.problem({'query:1': result}))

    def test_unknown_nonfinite_partial_and_reversed_evidence_does_not_pass(self):
        for change in (lambda d: d.update(status='error'), lambda d: d.update(partial=True),
                       lambda d: d['windows'][0].update(value=None), lambda d: d['windows'][1].update(value='NaN')):
            data=copy.deepcopy(CPU);change(data)
            self.assertIsNotNone(comparison().problem({'query:1': data}))
        reversed_claim = comparison();reversed_claim.baseline, reversed_claim.compared = 'during', 'before'
        self.assertIn('chronological', reversed_claim.problem({'query:1': CPU}))

    def test_comparison_must_cite_its_own_source(self):
        value = Diagnosis.model_validate(report())
        value.claims[0].comparison.query_id = 'query:2'
        with self.assertRaisesRegex(ValueError, 'own claim'):
            value.validate_sources({'query:1': {'tool': 'aggregate_metrics', 'status': 'ok'}})

    def test_generic_diagnosis_has_no_fixed_cause_or_dependency_fields(self):
        value=Diagnosis.model_validate(report())
        self.assertEqual(value.claim_problems({'query:1': CPU}), [])
        self.assertNotIn('mechanism_type', value.model_dump())
        self.assertNotIn('dependency_scope', value.model_dump())


class InvestigationTests(unittest.TestCase):
    setUp = harness.AgentTests.setUp



    def test_cpu_diagnosis_can_finish_without_any_dependency_query(self):
        selected = call('aggregate_metrics', metric='cgroup_cpu_throttled_seconds_total',
                        filters=[{'field':'service_name','value':'frontend'}], statistic='counter_rate',
                        windows=[{k:v for k,v in w.items() if k!='value'} for w in CPU['windows']])
        client = FakeModel([selected, message('Measured [query:1]', **report())])
        with patch.object(self.monitoring, 'aggregate_metrics', return_value=QueryResult({k:v for k,v in CPU.items() if k not in ('tool','status')}, [])), \
             patch.object(self.monitoring, 'compare_dependency') as dependency:
            diagnose(self.monitoring, self.output, model=client, tracing=False, max_turns=2)
        dependency.assert_not_called()
        self.query.assert_not_called()
        self.assertEqual(client.choices, ['auto', 'none'])
        result=json.loads((self.output/'diagnosis.json').read_text())
        self.assertEqual(result['mechanism'], report()['mechanism'])
        self.assertEqual(result['localized_service'], 'frontend')

    def test_qualitative_error_diagnosis_does_not_require_numeric_or_dependency_evidence(self):
        args=report('Authentication failures follow a config reload', mechanism='Authentication configuration mismatch',
                    claims=[dict(kind='inference', text='Configuration mismatch', query_ids=['query:1'], comparison=None)])
        client=FakeModel([call('query_logs', query='{job="hotel-reservation"}',
                                   start_utc=self.context['start_utc'], end_utc=self.context['end_utc'],
                                   step_seconds=10, limit=10, direction='forward'), message('Evidence [query:1]', **args)])
        logs=QueryResult({'entries':[{'fields':{'event':'config.reloaded','auth_error':'issuer_mismatch','db_attempted':False}}]},[])
        with patch.object(self.monitoring,'query_logs',return_value=logs), patch.object(self.monitoring,'compare_dependency') as dependency:
            diagnose(self.monitoring, self.output, model=client, tracing=False, max_turns=6)
        dependency.assert_not_called()
        self.query.assert_not_called()
        self.assertEqual(len(client.requests),2)
        self.assertEqual(json.loads((self.output/'diagnosis.json').read_text())['mechanism'], 'Authentication configuration mismatch')

    def test_even_a_dominant_database_trace_does_not_force_comparison(self):
        trace = QueryResult({'spans': [dict(service='profile',operation='mongo_profile',duration_ms=200,
                             tags={'dependency.name':'mongodb-profile','db.system.name':'mongodb'})]}, [])
        client=FakeModel([call('get_trace',trace_id='abc',offset=0,limit=100), call(), message('Unresolved [query:1]')])
        with patch.object(self.monitoring,'get_trace',return_value=trace), patch.object(self.monitoring,'compare_dependency') as dependency:
            diagnose(self.monitoring,self.output,model=client,tracing=False)
        dependency.assert_not_called()
        self.assertEqual(client.choices,['auto']*3)

    def test_failed_numeric_claim_returns_feedback_without_forcing_a_tool(self):
        self.query.return_value = QueryResult({k:v for k,v in CPU.items() if k not in ('tool','status')}, [])
        bad=report();bad['claims'][0]['comparison']['direction']='decreased'
        reasoning=harness.ResponseReasoningItem(type='reasoning',id='reasoning',summary=[],encrypted_content='checkpoint-state')
        client=FakeModel([[reasoning,*call()], message('Bad [query:1]',**bad), message('Corrected [query:1]',**report(classification='inconclusive', mechanism='Cause unresolved'))])
        diagnose(self.monitoring,self.output,model=client,tracing=False,max_turns=5)
        self.assertEqual(client.choices,['auto']*3)
        self.assertEqual(self.query.call_count,1)
        self.assertTrue(any(i.get('encrypted_content')=='checkpoint-state' for i in client.requests[2]['input']))
        self.assertEqual(json.loads((self.output/'checkpoints.json').read_text())[0]['action'],'request_claim_evidence')

    def test_budget_exhaustion_removes_only_unverified_claims_and_keeps_detection(self):
        self.query.return_value=QueryResult({k:v for k,v in CPU.items() if k not in ('tool','status')}, [])
        bad=report();bad['claims'][0]['comparison']['direction']='decreased'
        bad['claims'].append(dict(kind='observation',text='Requests completed',query_ids=['query:1'],comparison=None))
        client=FakeModel([call(),message('Draft [query:1]',**bad)])
        diagnose(self.monitoring,self.output,model=client,tracing=False,max_turns=2)
        result=json.loads((self.output/'diagnosis.json').read_text())
        self.assertEqual(result['classification'],'degraded')
        self.assertEqual(result['claims'][0]['text'],'Requests completed')
        self.assertEqual(result['claims'][1]['kind'],'limitation')
        self.assertEqual(len(client.requests),2)
