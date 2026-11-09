import unittest

from evidence import Comparison, describe_evidence, planned_measurements
from incident import Incident
from investigation_state import Assessment, CausalTest, InvestigationState, QueryIntent


START, MID, END = '1970-01-01T00:00:00Z', '1970-01-01T00:00:20Z', '1970-01-01T00:00:40Z'
INCIDENT = Incident('Requests are slower', START, END)
WINDOWS = [dict(label='reference', start_utc=START, end_utc=MID), dict(label='changed', start_utc=MID, end_utc=END)]


def metric(metric='rpc_server_call_duration_seconds', statistic='duration_mean', values=(.01, .1)):
    args = dict(metric=metric, filters=[], statistic=statistic, windows=WINDOWS)
    unit = 'seconds/second' if metric == 'cpu_seconds_total' else 'native metric units/second' if statistic == 'counter_rate' else 'seconds'
    data = dict(metric=metric, statistic=statistic, filters=[], units=unit, partial=False,
                comparison_fields={'value': {'units': unit}},
                windows=[{**window, 'value': value} for window, value in zip(WINDOWS, values)])
    data.update(tool='aggregate_metrics', status='ok', evidence=describe_evidence('aggregate_metrics', args, data))
    return args, data


def comparison(plan, ref='query:1', field='value', direction='increased'):
    return Comparison(query_id=ref, field=field, baseline='reference', compared='changed', direction=direction, measurement=plan)


def state_with(name, args, data, ref='query:1'):
    state = InvestigationState({'H1': dict(supporting_queries=[], contradicting_queries=[]),
                                'H2': dict(supporting_queries=[], contradicting_queries=[])})
    plans = planned_measurements(name, args, INCIDENT)
    for h in state.hypotheses.values():
        h['prediction'] = dict(kind='quantitative',entity=plans[0].entity if plans else '',quantity=plans[0].quantity if plans else '',
                               population=[],direction='increased')
    intent = QueryIntent(question='Which quantity changed?', hypothesis_ids=['H1','H2'], prediction='The quantities distinguish the explanations',
                         assessments=[], measurements=plans)
    state.measured(ref, intent, 1, 'ok', result=data)
    return state, plans


class EvidenceTests(unittest.TestCase):
    def test_request_duration_does_not_establish_operation_duration(self):
        args, data = metric()
        state, plans = state_with('aggregate_metrics', args, data)
        wrong = plans[0].model_copy(update={'quantity': 'duration_per_operation'})
        bad = Assessment(query_id='query:1', hypothesis_id='H1', outcome='supports', finding='Operation latency rose', comparison=comparison(wrong))
        with self.assertRaisesRegex(ValueError, 'quantity mismatch'):
            state.apply_assessments([bad])
        self.assertEqual(state.assessments, {})
        good = bad.model_copy(update={'finding': 'Request latency rose', 'comparison': comparison(plans[0])})
        state.apply_assessments([good])
        self.assertEqual(state.hypotheses['H1']['supporting_queries'], ['query:1'])

    def test_correctly_typed_request_data_cannot_confirm_an_operation_prediction(self):
        args, data = metric()
        state, plans = state_with('aggregate_metrics',args,data)
        state.hypotheses['H1']['prediction']['quantity'] = 'duration_per_operation'
        a = Assessment(query_id='query:1',hypothesis_id='H1',outcome='supports',finding='The database got slower',comparison=comparison(plans[0]))
        with self.assertRaisesRegex(ValueError, 'does not test'):
            state.apply_assessments([a])

    def test_entity_units_population_and_windows_must_match(self):
        args, data = metric()
        _, plans = state_with('aggregate_metrics', args, data)
        for change, message in [({'entity':'another_metric'},'entity'), ({'units':'milliseconds'},'units'),
                                ({'population':[{'field':'route','value':'other'}]},'population'),
                                ({'windows':[{'start_utc':MID,'end_utc':END}]},'intervals')]:
            plan = plans[0].model_validate({**plans[0].model_dump(), **change})
            self.assertIn(message, comparison(plan).problem({'query:1':data}))

    def test_discovery_cannot_be_causal_support(self):
        data = dict(status='ok', evidence=describe_evidence('discover_schema', {}, {'metric_names':['some_metric']}))
        state, _ = state_with('discover_schema', {}, data)
        with self.assertRaisesRegex(ValueError, 'Schema discovery'):
            state.apply_assessments([Assessment(query_id='query:1',hypothesis_id='H1',outcome='supports',finding='The metric exists')])

    def test_trace_examples_cannot_pass_as_a_quantitative_cause(self):
        data = dict(status='ok', evidence=describe_evidence('get_trace', {}, {'spans':[]}))
        state, _ = state_with('get_trace', {}, data)
        state.apply_assessments([Assessment(query_id='query:1',hypothesis_id=h,outcome=o,finding='A path example')
                                 for h,o in [('H1','supports'),('H2','contradicts')]])
        test = CausalTest(kind='quantitative',leading_hypothesis_id='H1',supporting_query_id='query:1',
                         alternative_hypothesis_id='H2',contradicting_query_id='query:1',explanation='A proposed attribution')
        self.assertIn('typed population', state.causal_problem(test))
        test.kind = 'qualitative'
        for h in state.hypotheses.values():
            h['prediction']['kind'] = 'qualitative'
        self.assertIn('Timing-only', state.causal_problem(test))

    def test_work_per_request_and_operation_duration_are_distinct_tests(self):
        scope = dict(service='inventory', dependency='store', operation='lookup', parent_rpc_service='Inventory', parent_rpc_method='Get')
        args = {**scope, 'windows': WINDOWS}
        data = dict(tool='compare_dependency',status='ok',scope=scope,partial=False,
                    windows=[{**w,'duration_per_operation_ms':20.,'operations_per_request':work,'adequate_coverage':True}
                             for w,work in zip(WINDOWS,(.1,1.))])
        data['evidence'] = describe_evidence('compare_dependency',args,data)
        state, plans = state_with('compare_dependency',args,data)
        duration, work = plans
        state.hypotheses['H1']['prediction']['quantity'] = 'operations_per_request'
        state.apply_assessments([
            Assessment(query_id='query:1',hypothesis_id='H1',outcome='supports',finding='More operations per request',
                       comparison=comparison(work,field='operations_per_request')),
            Assessment(query_id='query:1',hypothesis_id='H2',outcome='contradicts',finding='Individual operation duration stayed stable',
                       comparison=comparison(duration,field='duration_per_operation_ms',direction='unchanged'))])
        test = CausalTest(kind='quantitative',leading_hypothesis_id='H1',supporting_query_id='query:1',
                         alternative_hypothesis_id='H2',contradicting_query_id='query:1',explanation='Work increased while time per operation stayed stable')
        self.assertIsNone(state.causal_problem(test))

    def test_valid_source_is_not_enough_without_the_requested_measurement(self):
        args, data = metric()
        state, plans = state_with('aggregate_metrics', args, data)
        state.measurements['query:1']['measurements'][0]['quantity'] = 'duration_per_operation'
        with self.assertRaisesRegex(ValueError, 'not requested'):
            state.apply_assessments([Assessment(query_id='query:1',hypothesis_id='H1',outcome='supports',finding='A change',comparison=comparison(plans[0]))])

    def test_existing_typed_measurement_can_inform_a_new_hypothesis(self):
        args, data = metric()
        state, plans = state_with('aggregate_metrics',args,data)
        state.hypotheses['H3'] = dict(prediction=dict(kind='quantitative',entity=plans[0].entity,quantity=plans[0].quantity,population=[],direction='increased'))
        state.apply_assessments([Assessment(query_id='query:1',hypothesis_id='H3',outcome='supports',finding='Existing data fit this new prediction',comparison=comparison(plans[0]))])
        self.assertEqual(state.history[-1]['basis'],'retrospective_interpretation')

    def test_backend_warnings_in_native_series_are_not_valid_change_evidence(self):
        source = dict(status='ok',partial=False,warnings=['incomplete backend response'],series=[{'samples':[[START,'1'],[END,'2']]}])
        assertion = Comparison(query_id='query:1',field='value',baseline=START,compared=END,direction='increased')
        self.assertIn('warnings',assertion.problem({'query:1':source}))

    def test_support_must_agree_with_the_hypothesis_predicted_direction(self):
        args, data = metric()
        state, plans = state_with('aggregate_metrics',args,data)
        state.hypotheses['H1']['prediction']['direction'] = 'decreased'
        with self.assertRaisesRegex(ValueError, 'direction'):
            state.apply_assessments([Assessment(query_id='query:1',hypothesis_id='H1',outcome='supports',finding='A rise',comparison=comparison(plans[0]))])

    def test_grouped_measurement_keeps_the_selected_population(self):
        args, data = metric()
        data['groups'] = [{'id':'g1','labels':{'route':'/lookup'}}]
        for row in data['windows']:
            row['group'] = 'g1'
        data['evidence'] = describe_evidence('aggregate_metrics',args,data)
        state, plans = state_with('aggregate_metrics',args,data)
        selected = plans[0].model_validate({**plans[0].model_dump(),'population':[{'field':'route','value':'/lookup'}]})
        state.apply_assessments([Assessment(query_id='query:1',hypothesis_id='H1',outcome='supports',finding='The selected route changed',comparison=comparison(selected))])
        self.assertIn('population',comparison(plans[0]).problem({'query:1':data}))

    def test_disjoint_reference_and_changed_intervals_do_not_distinguish_causes(self):
        a1, d1 = metric('cpu_seconds_total','counter_rate',(.01,.8))
        a2, d2 = metric('requests_total','counter_rate',(100.,100.))
        shifted = [dict(label='reference',start_utc='1970-01-01T00:01:00Z',end_utc='1970-01-01T00:01:20Z'),
                   dict(label='changed',start_utc='1970-01-01T00:01:20Z',end_utc='1970-01-01T00:01:40Z')]
        a2['windows'] = shifted
        d2['windows'] = [{**w,'value':100.} for w in shifted]
        state, p1 = state_with('aggregate_metrics',a1,d1)
        p2 = planned_measurements('aggregate_metrics',a2,Incident('Observe',START,'1970-01-01T00:02:00Z'))
        state.hypotheses['H2']['prediction'].update(entity=p2[0].entity,quantity=p2[0].quantity)
        request = QueryIntent(question='Check the alternate signal',hypothesis_ids=['H2'],prediction='It would rise',assessments=[],measurements=p2)
        state.measured('query:2',request,1,'ok',result=d2)
        state.apply_assessments([
            Assessment(query_id='query:1',hypothesis_id='H1',outcome='supports',finding='Resource rose',comparison=comparison(p1[0])),
            Assessment(query_id='query:2',hypothesis_id='H2',outcome='contradicts',finding='Load stayed flat',comparison=comparison(p2[0],'query:2',direction='unchanged'))])
        test = CausalTest(kind='quantitative',leading_hypothesis_id='H1',supporting_query_id='query:1',alternative_hypothesis_id='H2',contradicting_query_id='query:2',explanation='A proposed distinction')
        self.assertIn('disjoint',state.causal_problem(test))

    def test_request_slowdown_is_localization_not_a_supported_mechanism(self):
        a1, d1 = metric()
        a2, d2 = metric('requests_total','counter_rate',(100.,100.))
        state, p1 = state_with('aggregate_metrics',a1,d1)
        p2 = planned_measurements('aggregate_metrics',a2,INCIDENT)
        state.hypotheses['H2']['prediction'].update(entity=p2[0].entity,quantity=p2[0].quantity)
        state.measured('query:2',QueryIntent(question='Was load higher?',hypothesis_ids=['H2'],prediction='Load rises',assessments=[],measurements=p2),1,'ok',result=d2)
        state.apply_assessments([
            Assessment(query_id='query:1',hypothesis_id='H1',outcome='supports',finding='The RPC got slower',comparison=comparison(p1[0])),
            Assessment(query_id='query:2',hypothesis_id='H2',outcome='contradicts',finding='Load stayed flat',comparison=comparison(p2[0],'query:2',direction='unchanged'))])
        test = CausalTest(kind='quantitative',leading_hypothesis_id='H1',supporting_query_id='query:1',alternative_hypothesis_id='H2',contradicting_query_id='query:2',explanation='A request is slower')
        self.assertIn('localizes',state.causal_problem(test))
