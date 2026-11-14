import unittest

from evidence import Comparison, describe_evidence, planned_measurements
from incident import Incident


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


def plans_for(name, args):
    return planned_measurements(name, args, INCIDENT)


class EvidenceTests(unittest.TestCase):
    def test_request_duration_does_not_establish_operation_duration(self):
        args, data = metric()
        plans = plans_for('aggregate_metrics', args)
        wrong = plans[0].model_copy(update={'quantity': 'duration_per_operation'})
        self.assertIn('quantity mismatch', comparison(wrong).problem({'query:1': data}))
        self.assertIsNone(comparison(plans[0]).problem({'query:1': data}))

    def test_entity_units_population_and_windows_must_match(self):
        args, data = metric()
        plans = plans_for('aggregate_metrics', args)
        for change, message in [({'entity':'another_metric'},'entity'), ({'units':'milliseconds'},'units'),
                                ({'population':[{'field':'route','value':'other'}]},'population'),
                                ({'windows':[{'start_utc':MID,'end_utc':END}]},'intervals')]:
            plan = plans[0].model_validate({**plans[0].model_dump(), **change})
            self.assertIn(message, comparison(plan).problem({'query:1':data}))

    def test_declared_direction_must_match_the_measured_change(self):
        args, data = metric()
        plan = plans_for('aggregate_metrics', args)[0]
        self.assertIn('did not decrease', comparison(plan, direction='decreased').problem({'query:1': data}))
        self.assertIn('beyond the declared tolerance', comparison(plan, direction='unchanged').problem({'query:1': data}))

    def test_work_per_request_and_operation_duration_are_distinct_measurements(self):
        scope = dict(service='inventory', dependency='store', operation='lookup', parent_rpc_service='Inventory', parent_rpc_method='Get')
        args = {**scope, 'windows': WINDOWS}
        data = dict(tool='compare_dependency',status='ok',scope=scope,partial=False,
                    windows=[{**w,'duration_per_operation_ms':20.,'operations_per_request':work,'adequate_coverage':True}
                             for w,work in zip(WINDOWS,(.1,1.))])
        data['evidence'] = describe_evidence('compare_dependency',args,data)
        duration, work = plans_for('compare_dependency', args)
        results = {'query:1': data}
        self.assertIsNone(comparison(work, field='operations_per_request').problem(results))
        self.assertIsNone(comparison(duration, field='duration_per_operation_ms', direction='unchanged').problem(results))
        self.assertIn('did not increase', comparison(duration, field='duration_per_operation_ms').problem(results))

    def test_dependency_quantities_require_dependency_population_measurements(self):
        _, data = metric()
        assertion = Comparison(query_id='query:1', field='operations_per_request', baseline='reference', compared='changed', direction='increased')
        self.assertIn('population measurements', assertion.problem({'query:1': {**data, 'comparison_fields': None}}))

    def test_backend_warnings_in_native_series_are_not_valid_change_evidence(self):
        source = dict(status='ok',partial=False,warnings=['incomplete backend response'],series=[{'samples':[[START,'1'],[END,'2']]}])
        assertion = Comparison(query_id='query:1',field='value',baseline=START,compared=END,direction='increased')
        self.assertIn('warnings',assertion.problem({'query:1':source}))

    def test_grouped_measurement_keeps_the_selected_population(self):
        args, data = metric()
        data['groups'] = [{'id':'g1','labels':{'route':'/lookup'}}]
        for row in data['windows']:
            row['group'] = 'g1'
        data['evidence'] = describe_evidence('aggregate_metrics',args,data)
        plans = plans_for('aggregate_metrics', args)
        selected = plans[0].model_validate({**plans[0].model_dump(),'population':[{'field':'route','value':'/lookup'}]})
        self.assertIsNone(comparison(selected).problem({'query:1': data}))
        self.assertIn('population',comparison(plans[0]).problem({'query:1':data}))
