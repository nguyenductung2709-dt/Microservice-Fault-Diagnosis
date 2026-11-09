import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from faults import Fault
from run import Workload, assess
from telemetry import SERVICES
from diagnostics import control_checks, transfer_checks
import cpu_lease


class Docker:
    project = 'local-test'
    def __init__(self):
        self.quota = 0
        self.period = 100000
        self.calls = []
    def container(self, service):return 'owned-frontend'
    def inspect(self, container):
        return {'State': {'Running':True,'Paused':False}, 'HostConfig':{'NanoCpus':0, 'CpuPeriod':self.period, 'CpuQuota':self.quota}}
    def run(self,*args):
        self.calls.append(args)
        if args[0]=='update':
            self.period=int(args[2])
            if int(args[4]):self.quota=int(args[4])  # Docker zero-valued updates can be no-ops.
        return ''


class TransferTests(unittest.TestCase):
    def test_cpu_budget_restores_original_after_partial_mutation(self):
        with tempfile.TemporaryDirectory() as directory:
            docker=Docker();fault=Fault(docker,Path(directory)/'recovery.json')
            fault.prepare('frontend-cpu-throttle','test',20)
            update=docker.run
            def partial(*args):
                update(*args)
                if args[0]=='update' and args[4]=='5000':raise RuntimeError('connection lost after update')
            docker.run=partial
            with patch('faults.subprocess.Popen') as lease, self.assertRaises(RuntimeError):
                fault.apply()
            self.assertEqual(docker.quota,5000)
            lease.assert_called_once()
            Fault(docker,fault.journal).restore()
            self.assertEqual(docker.quota,-1)
            self.assertTrue(json.loads(fault.journal.read_text())['cleanup_complete'])

    def test_cpu_cleanup_does_not_overwrite_external_budget_change(self):
        with tempfile.TemporaryDirectory() as directory:
            docker=Docker();fault=Fault(docker,Path(directory)/'recovery.json')
            fault.prepare('frontend-cpu-throttle','test',20)
            with patch('faults.subprocess.Popen'):fault.apply()
            docker.quota=50000
            with self.assertRaisesRegex(RuntimeError,'externally'):fault.restore()
            self.assertEqual(docker.quota,50000)

    def test_expired_cpu_lease_uses_the_saved_journal(self):
        with tempfile.TemporaryDirectory() as directory:
            journal=Path(directory)/'recovery.json'
            journal.write_text(json.dumps({'cleanup_complete':False,'expires_unix':0,'project':'local-test'}))
            with patch('cpu_lease.Docker') as docker,patch('cpu_lease.Fault') as fault:
                cpu_lease.expire(journal)
            fault.assert_called_once_with(docker.return_value,journal)
            fault.return_value.restore.assert_called_once()

    def test_normal_mix_keeps_alternation_and_control_changes_composition(self):
        workload=Workload('http://unused',60,3)
        self.addCleanup(workload.stop)
        self.assertEqual([workload.route_for(i) for i in range(4)],['/hotels','/restaurants','/hotels','/restaurants'])
        workload.hotel_weight=2
        self.assertEqual(sum(workload.route_for(i)=='/hotels' for i in range(100)),20)
        workload.hotel_weight=8
        self.assertEqual(sum(workload.route_for(i)=='/hotels' for i in range(100)),80)

    def test_mix_validation_requires_stable_route_conditioned_performance(self):
        stats={p:{'requests':1000,'mean_ms':5} for p in ('baseline','incident','recovery')}
        routes={route:{p:{'requests':(100 if route=='/hotels' else 900) if p!='incident' else (900 if route=='/hotels' else 100),
                            'mean_ms':5,'p95_ms':5,'p99_ms':10,'success_rate':1} for p in stats} for route in ('/hotels','/restaurants')}
        result=transfer_checks('workload-mix',{},stats,routes,[],True)
        self.assertTrue(all(result.values()))
        routes['/hotels']['incident']['mean_ms']=50
        self.assertFalse(transfer_checks('workload-mix',{},stats,routes,[],True)['no_route_latency_regression'])

    def test_mix_control_rejects_tail_regression_even_when_mean_is_stable(self):
        stats = {phase: {'requests': 1000} for phase in ('baseline', 'incident', 'recovery')}
        routes = {route: {phase: {'requests': 200 if (route == '/hotels') == (phase != 'incident') else 800,
                                  'mean_ms': 3, 'p95_ms': 5, 'p99_ms': 10, 'success_rate': 1}
                          for phase in stats} for route in ('/hotels', '/restaurants')}
        self.assertTrue(all(transfer_checks('workload-mix', {}, stats, routes, [], True).values()))
        for phase in ('incident', 'recovery'):
            changed = copy.deepcopy(routes)
            changed['/hotels'][phase]['p99_ms'] = 40
            self.assertFalse(transfer_checks('workload-mix', {}, stats, changed, [], True)['no_route_latency_regression'])

    def test_healthy_control_also_requires_coverage_and_no_tail_regression(self):
        routes = {'/a': {phase: {'requests': 200, 'mean_ms': 3, 'p95_ms': 5, 'p99_ms': 10}
                          for phase in ('baseline', 'incident', 'recovery')}}
        self.assertTrue(all(control_checks(routes).values()))
        routes['/a']['incident']['p99_ms'] = 40
        self.assertFalse(control_checks(routes)['no_route_latency_regression'])
        routes['/a']['baseline']['requests'] = 2
        self.assertFalse(control_checks(routes)['route_samples_sufficient'])
        self.assertFalse(control_checks({})['no_route_latency_regression'])

    def test_cpu_impact_uses_route_tails_when_the_aggregate_is_flat(self):
        phases = {p: {'start_unix_ns': i * 20_000_000_000, 'end_unix_ns': (i + 1) * 20_000_000_000}
                  for i, p in enumerate(('baseline', 'incident', 'recovery'))}
        stats = {p: {'requests': 400, 'mean_ms': 5, 'p95_ms': 10, 'p99_ms': 15} for p in phases}
        routes = {'/a': {p: {**v, 'success_rate': 1} for p, v in stats.items()}}
        routes['/a']['incident']['p99_ms'] = 40
        series = [
            {'metric': {'__name__': 'cgroup_cpu_limit_cores', 'service_name': 'frontend'}, 'values': [[30, '.05']]},
            {'metric': {'__name__': 'cgroup_cpu_throttled_seconds_total', 'service_name': 'frontend'},
             'values': [[2, '0'], [18, '0'], [22, '.1'], [38, '5'], [42, '5'], [58, '5']]}]
        checks = transfer_checks('frontend-cpu-throttle', phases, stats, routes, series, True)
        self.assertTrue(all(checks.values()))
        routes['/a']['recovery']['p99_ms'] = 40
        self.assertFalse(transfer_checks('frontend-cpu-throttle', phases, stats, routes, series, True)['request_latency_recovers'])


    def test_warmup_saturation_is_excluded_but_observed_window_saturation_is_not(self):
        phases={p:{'start_unix_ns':i*20_000_000_000,'end_unix_ns':(i+1)*20_000_000_000}
                for i,p in enumerate(('baseline','incident','recovery'))}
        rows=[dict(route='/hotels',phase=p,started_unix_ns=b['start_unix_ns'],status=200,
                   valid_response=True,duration_ms=1,error_type='') for p,b in phases.items()]
        dropped=dict(route='/hotels',phase='warmup',started_unix_ns=-1,status=0,
                     valid_response=False,duration_ms=0,error_type='load_generator_saturated')
        metrics=[{'metric':{'__name__':'up','instance':s+':9464'},'values':[[10,'1'],[50,'1']]} for s in SERVICES]
        result=assess('healthy',phases,[*rows,dropped],metrics,[{}],[{'traceID':'a'}],[])
        self.assertTrue(result['checks']['generator_kept_up'])
        result=assess('healthy',phases,[*rows,{**dropped,'phase':'incident'}],metrics,[{}],[{'traceID':'a'}],[])
        self.assertFalse(result['checks']['generator_kept_up'])
