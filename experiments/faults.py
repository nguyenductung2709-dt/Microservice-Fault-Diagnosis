"""Reversible Docker faults; journals are private evaluation/control data."""

import gzip
import json
import subprocess
import sys
import time
from pathlib import Path

from database_proxy import POLICY_PATH


INSTALL_DELAY_POLICY = r'''
import json, os, sys
from pathlib import Path
path, token, value = Path(sys.argv[1]), sys.argv[2], json.loads(sys.argv[3])
temporary = path.with_name(path.name + '.' + token)
try:
    with temporary.open('x') as handle:
        json.dump(value, handle)
    os.link(temporary, path)
finally:
    temporary.unlink(missing_ok=True)
'''

REMOVE_DELAY_POLICY = r'''
import json, sys
from pathlib import Path
path, token = Path(sys.argv[1]), sys.argv[2]
if path.exists():
    if json.loads(path.read_text()).get('token') != token:
        raise RuntimeError('Refusing to remove another experiment delay policy')
    path.unlink()
path.with_name(path.name + '.' + token).unlink(missing_ok=True)
'''


SCENARIOS = {'healthy': {'title': 'Healthy control',
             'kind': 'none',
             'target': None,
             'expected_diagnosis': {'conclusion': 'No incident supported in the observed workload.',
                                    'evidence_to_check': ['Successful requests, available service targets, '
                                                          'and normal request traces.'],
                                    'limitations': ['Do not infer that unexercised endpoints or the entire '
                                                    'system are healthy.']}},
 'profile-cache-churn': {'title': 'Profile cache churn increases database work',
                         'kind': 'cache-churn',
                         'target': 'profile',
                         'expected_diagnosis': {'component': 'memcached-profile',
                                                'mechanism': 'cache_churn',
                                                'conclusion': 'Profile cache churn increases misses and '
                                                              'database reads per profile lookup.',
                                                'evidence_to_check': ['Compare profile cache misses and '
                                                                      'MongoDB reads per lookup before and '
                                                                      'during degradation.',
                                                                      'Compare dependency durations and '
                                                                      'request latency; services remain '
                                                                      'available.'],
                                                'limitations': ['Telemetry can establish cache churn, not '
                                                                'the exact external invalidation command.']}},
 'profile-db-latency': {'title': 'Profile database path latency',
                        'kind': 'db-latency',
                        'target': 'profile-db-hop',
                        'expected_diagnosis': {'component': 'mongodb-profile',
                                               'mechanism': 'database_latency',
                                               'conclusion': 'Profile database reads slow down without '
                                                             'cache-miss amplification.',
                                               'evidence_to_check': ['MongoDB dependency durations rise '
                                                                     'while reads per profile lookup remain '
                                                                     'comparable.',
                                                                     'Profile cache hit/miss observations '
                                                                     'distinguish this case from cache '
                                                                     'churn.'],
                                               'limitations': ['Application traces cannot distinguish '
                                                               'database execution time from delay on its '
                                                               'network path.']}}}


# Transfer checks are added after freezing the agent. These definitions and
# private journals are never inputs to its prompt or tools.
SCENARIOS['profile-db-latency']['params'] = {'delay_ms': 200}
SCENARIOS.update({
    'frontend-cpu-throttle': {'title': 'Frontend CPU budget contention', 'kind': 'cpu-budget', 'target': 'frontend',
        'params': {'cpu_quota': 5000}, 'rps': 15, 'expected_classification': 'degraded',
        'expected_diagnosis': {'component': 'frontend', 'mechanism': 'cpu_throttling',
            'conclusion': 'Frontend CPU throttling delays requests while dependency services remain available.',
            'evidence_to_check': ['Frontend CPU limit/throttling changes align with request latency.',
                                  'Compare caller-side waiting with downstream service behavior.'],
            'limitations': ['CPU throttling does not establish why an operator chose a quota.']}},
    'workload-mix': {'title': 'Workload composition control', 'kind': 'traffic-mix', 'target': None,
        'expected_classification': 'healthy',
        'expected_diagnosis': {'mechanism': 'workload_composition',
            'conclusion': 'Traffic shifts between endpoints without a route-level performance regression.',
            'evidence_to_check': ['Compare route proportions and route-conditioned latency, not just the aggregate mean.'],
            'limitations': ['Healthy exercised routes do not establish health of all endpoints.']}}
})


# Held-out generalization cases. Every fault is a latency degradation with no
# errors or crashes: alerts can show the symptom but do not name the cause.
DECOY = {'target': 'review', 'cpu_quota': 20000}
SCENARIOS.update({
    'rate-cache-latency': {'title': 'Rate cache network path latency', 'kind': 'link-latency', 'target': 'rate-memc-hop',
        'params': {'delay_ms': 40}, 'expected_classification': 'degraded',
        'expected_diagnosis': {'component': 'memcached-rate', 'mechanism': 'dependency_latency',
            'conclusion': 'Rate cache reads slow down while cache hits and reads per rate request stay unchanged.',
            'evidence_to_check': ['Rate memcached operation duration rises; operations per GetRates call stay comparable.',
                                  'Search-to-rate calls slow down; geo and profile paths do not.'],
            'limitations': ['Application telemetry cannot distinguish cache server time from delay on its network path.']}},
    'rate-cache-churn': {'title': 'Rate cache churn increases database work', 'kind': 'cache-churn', 'target': 'rate',
        'params': {'memcached': 'memcached-rate'}, 'expected_classification': 'degraded',
        'expected_diagnosis': {'component': 'memcached-rate', 'mechanism': 'cache_churn',
            'conclusion': 'Rate cache entries are repeatedly invalidated, so rate lookups miss and read MongoDB.',
            'evidence_to_check': ['Rate MongoDB reads per GetRates call rise from near zero.',
                                  'Rate cache operation duration does not explain the slowdown.'],
            'limitations': ['Telemetry can establish cache churn, not the exact external invalidation command.']}},
    'rate-cache-latency-decoy': {'title': 'Rate cache latency with an unrelated CPU decoy', 'kind': 'link-latency',
        'target': 'rate-memc-hop', 'params': {'delay_ms': 40}, 'decoy': DECOY, 'expected_classification': 'degraded',
        'expected_diagnosis': {'component': 'memcached-rate', 'mechanism': 'dependency_latency',
            'conclusion': 'Rate cache reads slow down. Simultaneous review CPU throttling is off the affected request path.',
            'evidence_to_check': ['Rate memcached operation duration rises with hotel request latency.',
                                  'Review is throttled but is not called by the affected routes.'],
            'limitations': ['Application telemetry cannot distinguish cache server time from delay on its network path.']}},
    'review-decoy-control': {'title': 'Unrelated CPU decoy control', 'kind': 'none', 'target': None, 'decoy': DECOY,
        'expected_classification': 'healthy',
        'expected_diagnosis': {'mechanism': 'no_user_impact',
            'conclusion': 'Review CPU throttling occurs, but exercised routes do not call review and show no latency regression.',
            'evidence_to_check': ['Route-conditioned latency is stable while review is throttled.'],
            'limitations': ['Unexercised review endpoints could be affected.']}},
    'profile-db-latency-mild': {**SCENARIOS['profile-db-latency'], 'title': 'Mild profile database path latency',
        'params': {'delay_ms': 60}, 'expected_classification': 'degraded'},
    'frontend-cpu-throttle-mild': {**SCENARIOS['frontend-cpu-throttle'], 'title': 'Mild frontend CPU budget contention',
        'params': {'cpu_quota': 8000}, 'rps': 20},
})
SCENARIOS['profile-cache-churn']['params'] = {'memcached': 'memcached-profile'}

# New mechanism families, first recorded in test collection 2. Service hooks
# read owned, expiring policy files (hotel-reservation/faultpolicy).
SCENARIOS.update({
    'search-duplicate-rates': {'title': 'Search makes redundant rate calls', 'kind': 'policy', 'target': 'search',
        'params': {'policy_path': '/tmp/rca-search-duplicate-rates.json', 'value': 8}, 'expected_classification': 'degraded',
        'expected_diagnosis': {'component': 'search', 'mechanism': 'call_amplification',
            'conclusion': 'Search calls rate several times per request, like duplicated retries; each rate call stays fast.',
            'evidence_to_check': ['Search-to-rate calls per search request rise while rate time per call is unchanged.',
                                  'No error, cache-miss or database change explains the extra calls.'],
            'limitations': ['Telemetry shows redundant calls, not the code path that issued them.']}},
    'reservation-lock-contention': {'title': 'Reservation lock contention', 'kind': 'policy', 'target': 'reservation',
        'params': {'policy_path': '/tmp/rca-reservation-lock-hold.json', 'value': 15}, 'expected_classification': 'degraded',
        'expected_diagnosis': {'component': 'reservation', 'mechanism': 'lock_contention',
            'conclusion': 'Reservation requests wait inside the service on a slow critical section; its dependencies and CPU stay normal.',
            'evidence_to_check': ['Reservation server time rises while its cache and database calls stay fast.',
                                  'Reservation CPU use and throttling do not explain the added time.'],
            'limitations': ['Telemetry shows local waiting, not which lock is held.']}},
})

# Test collection 3: unseen variants of collection 2's families, a distractor,
# and a confusable mechanism (CPU budget inside the same service as the waiting
# fault). Recorded after agent v3 tuning on collection 2; never used for tuning.
SCENARIOS.update({
    'reservation-lock-contention-mild': {**SCENARIOS['reservation-lock-contention'], 'family': 'reservation-lock-contention',
        'title': 'Mild reservation lock contention',
        'params': {'policy_path': '/tmp/rca-reservation-lock-hold.json', 'value': 8}},
    'reservation-lock-contention-decoy': {**SCENARIOS['reservation-lock-contention'], 'family': 'reservation-lock-contention',
        'title': 'Reservation lock contention with an unrelated CPU decoy', 'decoy': DECOY},
    'search-duplicate-rates-mild': {**SCENARIOS['search-duplicate-rates'], 'family': 'search-duplicate-rates',
        'title': 'Search makes a few redundant rate calls',
        'params': {'policy_path': '/tmp/rca-search-duplicate-rates.json', 'value': 4}},
    'reservation-cpu-throttle': {'title': 'Reservation CPU budget contention', 'kind': 'cpu-budget', 'target': 'reservation',
        'params': {'cpu_quota': 5000}, 'expected_classification': 'degraded',
        'expected_diagnosis': {'component': 'reservation', 'mechanism': 'cpu_throttling',
            'conclusion': 'Reservation is CPU-throttled, so its requests are delayed inside the service while its dependencies stay fast.',
            'evidence_to_check': ['Reservation CPU throttling rises with its server time.',
                                  'Downstream cache and database services are not the source of the delay.'],
            'limitations': ['Throttling does not establish why the CPU budget was set.']}},
})
# Test collection 4: a fault family added after the agent was frozen and never
# seen during development. Geo spends extra CPU inside each lookup, like an
# inefficient code path shipped in a deploy; it is not CPU-limited, so nothing
# is throttled and no dependency changes. Expected answers were written before
# any agent run on these cases.
GEO_EXTRA_COMPUTATION = {'title': 'Geo does extra computation per lookup', 'kind': 'policy', 'target': 'geo',
    'family': 'geo-extra-computation',
    'params': {'policy_path': '/tmp/rca-geo-extra-ranking.json', 'value': 12}, 'expected_classification': 'degraded',
    'expected_diagnosis': {'component': 'geo', 'mechanism': 'extra_computation',
        'conclusion': 'Geo spends extra CPU computing inside each Nearby lookup: its server time and CPU use rise, '
                      'while it is not CPU-throttled and its callers and dependencies are unchanged.',
        'evidence_to_check': ['Search-to-geo time rises, mostly as self time inside the geo Nearby span.',
                              'Geo CPU usage rises without CPU throttling; call counts per request are unchanged.'],
        'limitations': ['Telemetry shows extra computation, not which code path performs it.']}}
SCENARIOS.update({
    'geo-extra-computation': GEO_EXTRA_COMPUTATION,
    'geo-extra-computation-decoy': {**GEO_EXTRA_COMPUTATION, 'title': 'Geo extra computation with an unrelated CPU decoy',
        'decoy': DECOY},
})
TEST_COLLECTION_4 = ('geo-extra-computation', 'geo-extra-computation-decoy')

TEST_COLLECTION_3 = ('reservation-lock-contention-mild', 'reservation-lock-contention-decoy', 'search-duplicate-rates-mild',
           'reservation-cpu-throttle', 'healthy')

# Fixed before collecting held-out cases. Tune only on dev; report test once.
DEV = ('healthy', 'workload-mix', 'profile-cache-churn', 'profile-db-latency', 'frontend-cpu-throttle')
for _name, _definition in SCENARIOS.items():
    _definition['split'] = 'dev' if _name in DEV else 'test'


CACHE_CHURN_HELPER = r'''
import os, socket, sys, time
token, duration = sys.argv[1], float(sys.argv[2])
host = sys.argv[3] if len(sys.argv) > 3 else 'memcached-profile'
prefix = '/tmp/rca-experiment-' + token
open(prefix + '.pid', 'w').write(str(os.getpid()))
deadline = time.monotonic() + duration
try:
    with socket.create_connection((host, 11211), timeout=2) as conn:
        conn.settimeout(2)
        stream = conn.makefile('rb')
        while time.monotonic() < deadline and not os.path.exists(prefix + '.stop'):
            # Only seeded hotel-ID keys; never flush unrelated cache contents.
            conn.sendall(b''.join(('delete %d\r\n' % key).encode() for key in range(1, 81)))
            for _ in range(80):
                reply = stream.readline()
                if reply not in (b'DELETED\r\n', b'NOT_FOUND\r\n'):
                    raise RuntimeError('cache invalidation failed')
            open(prefix + '.ready', 'w').close()
            time.sleep(.02)
finally:
    for suffix in ('.pid', '.ready'):
        if os.path.exists(prefix + suffix):
            os.unlink(prefix + suffix)
'''


CPU_BURNER = r'''
import os, sys, time
token, duration = sys.argv[1], float(sys.argv[2])
prefix = '/tmp/rca-experiment-' + token
open(prefix + '.pid', 'w').write(str(os.getpid()))
deadline = time.monotonic() + duration
try:
    open(prefix + '.ready', 'w').close()
    while time.monotonic() < deadline and not os.path.exists(prefix + '.stop'):
        for _ in range(100000):
            pass
finally:
    for suffix in ('.pid', '.ready'):
        if os.path.exists(prefix + suffix):
            os.unlink(prefix + suffix)
'''


def write_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    if path.suffix == ".gz":
        with gzip.open(temporary, "wt", encoding="utf-8") as handle:
            json.dump(value, handle, separators=(",", ":"), allow_nan=False)
    else:
        temporary.write_text(json.dumps(value, indent=2, allow_nan=False) + "\n")
    temporary.replace(path)


class Docker:
    def __init__(self, root, project=None):
        self.base = ["compose", "--project-directory", str(root)]
        if project:
            self.base += ["--project-name", project]
        self.config = json.loads(self.run(*self.base, "config", "--format", "json"))
        self.project = self.config["name"]

    def run(self, *arguments, timeout=45):
        result = subprocess.run(["docker", *arguments], capture_output=True, text=True, timeout=timeout)
        if result.returncode:
            raise RuntimeError(result.stderr.strip() or result.stdout.strip() or "Docker command failed")
        return result.stdout.strip()

    def container(self, service):
        ids = self.run(*self.base, "ps", "--all", "--quiet", service).splitlines()
        if len(ids) != 1:
            raise RuntimeError(f"Expected one {service} container; found {len(ids)}")
        return ids[0]

    def inspect(self, container):
        value = json.loads(self.run("inspect", container))[0]
        if value["Config"].get("Labels", {}).get("com.docker.compose.project") != self.project:
            raise RuntimeError("Refusing to change a container outside the selected Compose project")
        return value

    def url(self, service, port):
        for binding in self.config["services"][service].get("ports", []):
            if int(binding["target"]) == port:
                return "http://127.0.0.1:" + str(binding["published"])
        raise RuntimeError(f"No published port for {service}:{port}")


STOP_CACHE_WORKER = r'''
import os, signal, sys, time
prefix = '/tmp/rca-experiment-' + sys.argv[1]
open(prefix + '.stop', 'w').close()
for _ in range(60):
    if not os.path.exists(prefix + '.pid'):
        break
    time.sleep(.05)
if os.path.exists(prefix + '.pid'):
    pid = int(open(prefix + '.pid').read())
    try:
        command = open('/proc/%s/cmdline' % pid, 'rb').read()
        if sys.argv[1].encode() not in command:
            raise RuntimeError('Experiment worker ownership check failed')
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
for suffix in ('.pid', '.stop', '.ready'):
    if os.path.exists(prefix + suffix):
        os.unlink(prefix + suffix)
'''


def running(details, purpose):
    if not details["State"]["Running"] or details["State"]["Paused"]:
        raise RuntimeError(purpose)


class Fault:
    def __init__(self, docker, journal):
        self.docker = docker
        self.journal = Path(journal)
        self.state = json.loads(self.journal.read_text()) if self.journal.exists() else None

    def _cpu_budget(self, details, quota):
        config = details['HostConfig']
        if config.get('NanoCpus', 0):
            raise RuntimeError('CPU budget cases require a target without a NanoCpus setting')
        return {'original_cpu_period': config.get('CpuPeriod', 0) or 100000,
                'original_cpu_quota': config.get('CpuQuota', 0) or -1,
                'applied_cpu_period': 100000, 'applied_cpu_quota': quota}

    def _restore_cpu(self, container, budget):
        config = self.docker.inspect(container)['HostConfig']
        current = (config.get('CpuPeriod', 0) or 100000, config.get('CpuQuota', 0) or -1)
        original = (budget['original_cpu_period'], budget['original_cpu_quota'])
        applied = (budget['applied_cpu_period'], budget['applied_cpu_quota'])
        if config.get('NanoCpus', 0) or current not in (original, applied):
            raise RuntimeError('CPU budget changed externally; refusing to overwrite it')
        if current != original:
            # Zero-valued Docker updates can be a no-op; -1 explicitly
            # restores an unlimited CFS quota.
            self.docker.run('update', '--cpu-period', str(original[0]), '--cpu-quota', str(original[1]), container)
            restored = self.docker.inspect(container)['HostConfig']
            if (restored.get('CpuPeriod', 0) or 100000, restored.get('CpuQuota', 0) or -1) != original:
                raise RuntimeError('Original CPU budget was not restored')

    def _wait_ready(self, container, token, purpose):
        for _ in range(20):
            ready = self.docker.run("exec", container, "python3", "-c",
                "import os,sys; print(os.path.exists('/tmp/rca-experiment-' + sys.argv[1] + '.ready'))", token)
            if ready == "True":
                return
            time.sleep(.1)
        raise RuntimeError(purpose + " did not become ready")

    def prepare(self, scenario, token, duration):
        definition = SCENARIOS[scenario]
        params = definition.get('params', {})
        self.state = {"scenario": scenario, **{key: definition[key] for key in ("title", "kind", "target")},
                      "params": params, "project": self.docker.project,
                      "token": token, "duration": duration, "application_started": False,
                      "cleanup_complete": False}
        if definition["target"]:
            container = self.docker.container(definition["target"])
            details = self.docker.inspect(container)
            running(details, "Fault target must initially be running and unpaused")
            if definition["kind"] == "cache-churn":
                self.docker.run("exec", container, "python3", "--version")
            if definition["kind"] in ("db-latency", "link-latency", "policy"):
                exists = self.docker.run("exec", container, "python3", "-c",
                    "import os,sys; print(os.path.lexists(sys.argv[1]))", params.get('policy_path', str(POLICY_PATH)))
                if exists != "False":
                    raise RuntimeError("A fault policy already exists in the target; recover its experiment first")
            if definition['kind'] == 'cpu-budget':
                self.state.update(self._cpu_budget(details, params.get('cpu_quota', 5000)))
            self.state["container_id"] = container
        if definition.get('decoy'):
            decoy = definition['decoy']
            container = self.docker.container(decoy['target'])
            details = self.docker.inspect(container)
            running(details, "Decoy target must initially be running and unpaused")
            self.state['decoy'] = {'target': decoy['target'], 'container_id': container,
                                   **self._cpu_budget(details, decoy['cpu_quota'])}
        write_json(self.journal, self.state)

    def apply(self):
        # Save intent before the first mutation so partial injection is recoverable.
        self.state["application_started"] = True
        write_json(self.journal, self.state)
        kind, container, params = self.state["kind"], self.state.get("container_id"), self.state.get("params", {})
        if kind == 'cpu-budget' or self.state.get('decoy'):
            # Start a detached lease before any resource mutation. A killed
            # runner leaves both a recovery journal and a bounded expiry.
            self.state['expires_unix'] = time.time() + self.state['duration'] + 60
            write_json(self.journal, self.state)
            subprocess.Popen([sys.executable, '-B', str(Path(__file__).with_name('cpu_lease.py')), str(self.journal.resolve())],
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        if decoy := self.state.get('decoy'):
            # The decoy is throttled first, then loaded, so it cannot take spare host CPU.
            self.docker.run('update', '--cpu-period', str(decoy['applied_cpu_period']),
                            '--cpu-quota', str(decoy['applied_cpu_quota']), decoy['container_id'])
            self.docker.run("exec", "--detach", decoy['container_id'], "python3", "-c", CPU_BURNER,
                            self.state["token"] + "-decoy", str(self.state["duration"] + 60))
            self._wait_ready(decoy['container_id'], self.state["token"] + "-decoy", "Decoy CPU worker")
        if kind == 'cpu-budget':
            self.docker.run('update', '--cpu-period', str(self.state['applied_cpu_period']),
                            '--cpu-quota', str(self.state['applied_cpu_quota']), container)
        elif kind in ("db-latency", "link-latency"):
            policy = {"token": self.state["token"], "delay_ms": params.get("delay_ms", 200),
                      "expires_unix": time.time() + self.state["duration"] + 60}
            self.docker.run("exec", container, "python3", "-c", INSTALL_DELAY_POLICY,
                            str(POLICY_PATH), self.state["token"], json.dumps(policy, allow_nan=False))
        elif kind == "policy":
            policy = {"token": self.state["token"], "value": params["value"],
                      "expires_unix": time.time() + self.state["duration"] + 60}
            self.docker.run("exec", container, "python3", "-c", INSTALL_DELAY_POLICY,
                            params["policy_path"], self.state["token"], json.dumps(policy, allow_nan=False))
        elif kind == "cache-churn":
            self.docker.run("exec", "--detach", container, "python3", "-c", CACHE_CHURN_HELPER,
                            self.state["token"], str(self.state["duration"] + 60),
                            params.get("memcached", "memcached-profile"))
            self._wait_ready(container, self.state["token"], "Cache churn worker")

    def restore(self):
        if not self.state or self.state.get("cleanup_complete"):
            return
        if self.state["application_started"] and self.state.get("container_id"):
            container, kind = self.state["container_id"], self.state["kind"]
            details = self.docker.inspect(container)
            if kind == 'cpu-budget':
                self._restore_cpu(container, self.state)
            if kind in ("db-latency", "link-latency"):
                running(details, "Start the network hop before recovering its delay policy")
                self.docker.run("exec", container, "python3", "-c", REMOVE_DELAY_POLICY,
                                str(POLICY_PATH), self.state["token"])
            if kind == "policy":
                running(details, "Start the target service before recovering its fault policy")
                self.docker.run("exec", container, "python3", "-c", REMOVE_DELAY_POLICY,
                                self.state["params"]["policy_path"], self.state["token"])
            if kind == "cache-churn":
                running(details, "Start the target service before recovering its cache worker")
                self.docker.run("exec", container, "python3", "-c", STOP_CACHE_WORKER, self.state["token"])
        if self.state["application_started"] and (decoy := self.state.get('decoy')):
            details = self.docker.inspect(decoy['container_id'])
            running(details, "Start the decoy service before recovering its CPU worker")
            self.docker.run("exec", decoy['container_id'], "python3", "-c", STOP_CACHE_WORKER, self.state["token"] + "-decoy")
            self._restore_cpu(decoy['container_id'], decoy)
        self.state["cleanup_complete"] = True
        write_json(self.journal, self.state)
