import asyncio
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import database_proxy
from diagnostics import policy_checks, rate_dependency_checks, transfer_checks
from faults import CACHE_CHURN_HELPER, CPU_BURNER, DEV, INSTALL_DELAY_POLICY, REMOVE_DELAY_POLICY, STOP_CACHE_WORKER, SCENARIOS, Fault


PHASES = {p: {'start_unix_ns': i * 20_000_000_000, 'end_unix_ns': (i + 1) * 20_000_000_000}
          for i, p in enumerate(('baseline', 'incident', 'recovery'))}


def counter(name, points, **labels):
    """One cumulative series with two samples per phase: [(baseline), (incident), (recovery)] increases."""
    values, total = [], 0.0
    for i, increase in enumerate(points):
        values += [[i * 20 + 2, str(total)], [i * 20 + 18, str(total + increase)]]
        total += increase
    return {'metric': {'__name__': name, **labels}, 'values': values}


def stable_routes(**changed):
    routes = {route: {p: {'requests': 400, 'success_rate': 1, 'mean_ms': 5, 'p95_ms': 10, 'p99_ms': 15}
                      for p in PHASES} for route in ('/hotels', '/restaurants')}
    for phase, values in changed.items():
        routes['/hotels'][phase].update(values)
    return routes


class Docker:
    """Separate containers per service, with CPU budgets and owned workers."""
    project = 'local-test'

    def __init__(self, fail=None):
        self.fail, self.calls, self.cpu = fail, [], {}

    def container(self, service):
        return 'id-' + service

    def inspect(self, container):
        period, quota = self.cpu.get(container, (100000, 0))
        return {'State': {'Running': True, 'Paused': False},
                'HostConfig': {'NanoCpus': 0, 'CpuPeriod': period, 'CpuQuota': quota}}

    def run(self, *args):
        self.calls.append(args)
        if self.fail and self.fail(args):
            raise RuntimeError('injected command failure')
        if args[0] == 'update':
            quota = int(args[4])
            self.cpu[args[5]] = (int(args[2]), 0 if quota == -1 else quota)
        if any('.ready' in str(arg) for arg in args):
            return 'True'
        if any('os.path.lexists' in str(arg) for arg in args):
            return 'False'
        return ''

    def execs(self, script):
        return [call for call in self.calls if script in call]


class CatalogTests(unittest.TestCase):
    def test_split_is_fixed_and_every_case_has_an_expected_answer(self):
        self.assertEqual({n for n, d in SCENARIOS.items() if d['split'] == 'dev'}, set(DEV))
        self.assertGreaterEqual(sum(d['split'] == 'test' for d in SCENARIOS.values()), 6)
        for name, definition in SCENARIOS.items():
            with self.subTest(name=name):
                self.assertIn(definition.get('expected_classification', 'healthy' if name == 'healthy' else 'degraded'),
                              ('healthy', 'degraded'))
                self.assertTrue(definition['expected_diagnosis']['conclusion'])

    def test_held_out_faults_are_latency_degradations_not_crashes(self):
        for name, definition in SCENARIOS.items():
            self.assertIn(definition['kind'], ('none', 'traffic-mix', 'cache-churn', 'db-latency', 'link-latency', 'cpu-budget', 'policy'), name)

    def test_variants_change_strength_without_mutating_the_original(self):
        self.assertEqual(SCENARIOS['profile-db-latency']['params'], {'delay_ms': 200})
        self.assertEqual(SCENARIOS['profile-db-latency-mild']['params'], {'delay_ms': 60})
        self.assertEqual(SCENARIOS['frontend-cpu-throttle']['params'], {'cpu_quota': 5000})
        self.assertEqual(SCENARIOS['frontend-cpu-throttle-mild']['split'], 'test')


@patch('faults.subprocess.Popen')
class InjectionTests(unittest.TestCase):
    def fault(self, directory, scenario, docker):
        fault = Fault(docker, Path(directory) / 'recovery.json')
        fault.prepare(scenario, 'token', 20)
        return fault

    def test_link_latency_installs_the_configured_delay_on_the_rate_hop(self, _popen):
        with tempfile.TemporaryDirectory() as directory:
            docker = Docker()
            self.fault(directory, 'rate-cache-latency', docker).apply()
            install = docker.execs(INSTALL_DELAY_POLICY)[0]
            self.assertEqual(install[1], 'id-rate-memc-hop')
            self.assertEqual(json.loads(install[-1])['delay_ms'], 40)

    def test_cache_churn_targets_the_configured_memcached(self, _popen):
        with tempfile.TemporaryDirectory() as directory:
            docker = Docker()
            fault = self.fault(directory, 'rate-cache-churn', docker)
            fault.apply()
            launch = docker.execs(CACHE_CHURN_HELPER)[0]
            self.assertEqual((launch[2], launch[-1]), ('id-rate', 'memcached-rate'))
            fault.restore()
            self.assertEqual(docker.execs(STOP_CACHE_WORKER)[0][1], 'id-rate')

    def test_cpu_budget_uses_the_scenario_quota_and_restores_unlimited(self, popen):
        with tempfile.TemporaryDirectory() as directory:
            docker = Docker()
            fault = self.fault(directory, 'frontend-cpu-throttle-mild', docker)
            fault.apply()
            self.assertEqual(docker.cpu['id-frontend'], (100000, 8000))
            popen.assert_called_once()  # bounded lease starts before the mutation
            fault.restore()
            self.assertEqual(docker.cpu['id-frontend'], (100000, 0))

    def test_decoy_is_throttled_before_load_and_fully_restored(self, popen):
        with tempfile.TemporaryDirectory() as directory:
            docker = Docker()
            fault = self.fault(directory, 'rate-cache-latency-decoy', docker)
            fault.apply()
            popen.assert_called_once()
            update = next(i for i, c in enumerate(docker.calls) if c[0] == 'update')
            burner = next(i for i, c in enumerate(docker.calls) if CPU_BURNER in c)
            self.assertLess(update, burner)
            self.assertEqual(docker.cpu['id-review'], (100000, 20000))
            self.assertEqual(docker.calls[burner][2], 'id-review')
            fault.restore()
            self.assertEqual(docker.execs(STOP_CACHE_WORKER)[0][-1], 'token-decoy')
            self.assertEqual(docker.cpu['id-review'], (100000, 0))
            self.assertTrue(fault.state['cleanup_complete'])

    def test_policy_fault_installs_and_removes_its_owned_policy(self, _popen):
        with tempfile.TemporaryDirectory() as directory:
            docker = Docker()
            fault = self.fault(directory, 'search-duplicate-rates', docker)
            fault.apply()
            install = docker.execs(INSTALL_DELAY_POLICY)[0]
            self.assertEqual((install[1], install[-3]), ('id-search', '/tmp/rca-search-duplicate-rates.json'))
            policy = json.loads(install[-1])
            self.assertEqual((policy['token'], policy['value']), ('token', 8))
            fault.restore()
            remove = docker.execs(REMOVE_DELAY_POLICY)[0]
            self.assertEqual((remove[1], remove[-2], remove[-1]), ('id-search', '/tmp/rca-search-duplicate-rates.json', 'token'))
            self.assertTrue(fault.state['cleanup_complete'])

    def test_existing_policy_blocks_a_new_experiment(self, _popen):
        with tempfile.TemporaryDirectory() as directory:
            docker = Docker()
            original = docker.run
            docker.run = lambda *args: 'True' if any('os.path.lexists' in str(a) for a in args) else original(*args)
            with self.assertRaisesRegex(RuntimeError, 'already exists'):
                self.fault(directory, 'reservation-lock-contention', docker)

    def test_partial_decoy_launch_is_recovered_from_the_journal(self, _popen):
        with tempfile.TemporaryDirectory() as directory:
            docker = Docker(fail=lambda args: CPU_BURNER in args)
            with self.assertRaises(RuntimeError):
                self.fault(directory, 'review-decoy-control', docker).apply()
            self.assertEqual(docker.cpu['id-review'], (100000, 20000))
            docker.fail = None
            restored = Fault(docker, Path(directory) / 'recovery.json')
            restored.restore()
            self.assertEqual(docker.cpu['id-review'], (100000, 0))
            self.assertTrue(restored.state['cleanup_complete'])


class ValidationTests(unittest.TestCase):
    def rate_series(self, cache_ms, mongo_reads):
        calls = [400, 400, 400]
        return [counter('rpc_server_call_duration_seconds_count', calls, service_name='rate'),
                counter('dependency_operation_duration_seconds_count', calls, service_name='rate',
                        dependency_operation='memcached_get_multi_rate'),
                counter('dependency_operation_duration_seconds_sum', [c * ms / 1000 for c, ms in zip(calls, cache_ms)],
                        service_name='rate', dependency_operation='memcached_get_multi_rate'),
                counter('dependency_operation_duration_seconds_count', mongo_reads, service_name='rate',
                        dependency_operation='mongo_rate')]

    def test_rate_cache_latency_requires_slower_reads_without_database_amplification(self):
        checks = rate_dependency_checks('rate-cache-latency', PHASES, self.rate_series((1, 45, 1), (0, 0, 0)))
        self.assertTrue(all(checks.values()), checks)
        checks = rate_dependency_checks('rate-cache-latency', PHASES, self.rate_series((1, 45, 1), (0, 300, 0)))
        self.assertFalse(checks['no_rate_database_amplification'])
        checks = rate_dependency_checks('rate-cache-latency', PHASES, self.rate_series((1, 5, 1), (0, 0, 0)))
        self.assertFalse(checks['rate_cache_reads_slower'])

    def test_rate_cache_churn_requires_database_reads_per_call_to_rise(self):
        self.assertTrue(all(rate_dependency_checks('rate-cache-churn', PHASES, self.rate_series((1, 1, 1), (0, 400, 0))).values()))
        self.assertFalse(rate_dependency_checks('rate-cache-churn', PHASES, self.rate_series((1, 1, 1), (0, 40, 0)))['rate_database_work_amplified'])

    def test_decoy_control_requires_the_decoy_and_no_route_regression(self):
        decoy = SCENARIOS['review-decoy-control']['decoy']
        series = [{'metric': {'__name__': 'cgroup_cpu_limit_cores', 'service_name': 'review'}, 'values': [[30, '.2']]},
                  counter('cgroup_cpu_throttled_seconds_total', [0, 8, 0], service_name='review')]
        stats = {p: {'requests': 800} for p in PHASES}
        checks = transfer_checks('review-decoy-control', PHASES, stats, stable_routes(), series, True, None, decoy)
        self.assertTrue(all(checks.values()), checks)
        regressed = transfer_checks('review-decoy-control', PHASES, stats, stable_routes(incident={'mean_ms': 20, 'p95_ms': 40}),
                                    series, True, None, decoy)
        self.assertFalse(regressed['no_route_latency_regression'])
        self.assertFalse(transfer_checks('review-decoy-control', PHASES, stats, stable_routes(), [], True, None, decoy)['decoy_throttling_increased'])

    def test_mild_cpu_case_checks_its_own_budget(self):
        series = [{'metric': {'__name__': 'cgroup_cpu_limit_cores', 'service_name': 'frontend'}, 'values': [[30, '.08']]},
                  counter('cgroup_cpu_throttled_seconds_total', [0, 5, 0], service_name='frontend')]
        stats = {p: {'requests': 800} for p in PHASES}
        routes = stable_routes(incident={'mean_ms': 20, 'p95_ms': 40})
        params = SCENARIOS['frontend-cpu-throttle-mild']['params']
        self.assertTrue(transfer_checks('frontend-cpu-throttle-mild', PHASES, stats, routes, series, True, params)['cpu_budget_observed'])
        self.assertFalse(transfer_checks('frontend-cpu-throttle', PHASES, stats, routes, series, True, {'cpu_quota': 5000})['cpu_budget_observed'])


class PolicyValidationTests(unittest.TestCase):
    def test_duplicate_calls_need_more_calls_per_search_at_unchanged_rate_time(self):
        def series(calls, rate_ms):
            return [counter('rpc_server_call_duration_seconds_count', [100, 100, 100], service_name='search', rpc_method='search.Search/Nearby'),
                    counter('rpc_client_call_duration_seconds_count', calls, service_name='search', rpc_method='rate.Rate/GetRates'),
                    counter('rpc_server_call_duration_seconds_count', calls, service_name='rate'),
                    counter('rpc_server_call_duration_seconds_sum', [c * ms / 1000 for c, ms in zip(calls, rate_ms)], service_name='rate')]
        params = SCENARIOS['search-duplicate-rates']['params']
        self.assertTrue(all(policy_checks('search-duplicate-rates', PHASES, series([100, 900, 100], [1, 1, 1]), params).values()))
        self.assertFalse(policy_checks('search-duplicate-rates', PHASES, series([100, 150, 100], [1, 1, 1]), params)['rate_calls_per_search_amplified'])
        self.assertFalse(policy_checks('search-duplicate-rates', PHASES, series([100, 900, 100], [1, 9, 1]), params)['rate_time_per_call_unchanged'])

    def test_contention_needs_slower_service_with_fast_dependencies_and_no_throttling(self):
        def series(own_ms, dep_ms, throttle):
            return [counter('rpc_server_call_duration_seconds_count', [100] * 3, service_name='reservation'),
                    counter('rpc_server_call_duration_seconds_sum', [ms / 10 for ms in own_ms], service_name='reservation'),
                    counter('dependency_operation_duration_seconds_count', [200] * 3, service_name='reservation'),
                    counter('dependency_operation_duration_seconds_sum', [ms / 5 for ms in dep_ms], service_name='reservation'),
                    counter('cgroup_cpu_throttled_seconds_total', throttle, service_name='reservation')]
        self.assertTrue(all(policy_checks('reservation-lock-contention', PHASES, series([2, 20, 2], [1, 1, 1], [0, 0, 0]), {}).values()))
        self.assertFalse(policy_checks('reservation-lock-contention', PHASES, series([2, 20, 2], [1, 15, 1], [0, 0, 0]), {})['reservation_dependencies_unchanged'])
        self.assertFalse(policy_checks('reservation-lock-contention', PHASES, series([2, 20, 2], [1, 1, 1], [0, 5, 0]), {})['reservation_not_cpu_throttled'])


class ProxyTests(unittest.TestCase):
    def test_zero_baseline_hop_still_applies_an_injected_policy(self):
        async def forward_once():
            reader = asyncio.StreamReader()
            reader.feed_data(b'VALUE 1 0 1\r\n')
            reader.feed_eof()
            sleeps = []

            class Writer:
                def write(self, _data): pass
                async def drain(self): pass
                def can_write_eof(self): return False

            async def sleep(seconds):
                sleeps.append(seconds)
            with patch.object(database_proxy, 'effective_delay', return_value=.04), patch.object(database_proxy.asyncio, 'sleep', sleep):
                await database_proxy.forward(reader, Writer(), 0)
            return sleeps
        self.assertEqual(asyncio.run(forward_once()), [.04])


if __name__ == '__main__':
    unittest.main()
