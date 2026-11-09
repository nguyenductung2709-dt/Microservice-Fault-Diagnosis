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
SCENARIOS.update({
    'frontend-cpu-throttle': {'title': 'Frontend CPU budget contention', 'kind': 'cpu-budget', 'target': 'frontend',
        'expected_classification': 'degraded',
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


CACHE_CHURN_HELPER = r'''
import os, socket, sys, time
token, duration = sys.argv[1], float(sys.argv[2])
prefix = '/tmp/rca-experiment-' + token
open(prefix + '.pid', 'w').write(str(os.getpid()))
deadline = time.monotonic() + duration
try:
    with socket.create_connection(('memcached-profile', 11211), timeout=2) as conn:
        conn.settimeout(2)
        stream = conn.makefile('rb')
        while time.monotonic() < deadline and not os.path.exists(prefix + '.stop'):
            # Only seeded profile keys; never flush unrelated cache contents.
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
            raise RuntimeError('CPU helper ownership check failed')
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
for suffix in ('.pid', '.stop', '.ready'):
    if os.path.exists(prefix + suffix):
        os.unlink(prefix + suffix)
'''


class Fault:
    def __init__(self, docker, journal):
        self.docker = docker
        self.journal = Path(journal)
        self.state = json.loads(self.journal.read_text()) if self.journal.exists() else None

    def prepare(self, scenario, token, duration):
        definition = SCENARIOS[scenario]
        self.state = {"scenario": scenario, **{key: definition[key] for key in ("title", "kind", "target")},
                      "project": self.docker.project,
                      "token": token, "duration": duration, "application_started": False,
                      "cleanup_complete": False}
        if definition["target"]:
            container = self.docker.container(definition["target"])
            details = self.docker.inspect(container)
            if not details["State"]["Running"] or details["State"]["Paused"]:
                raise RuntimeError("Fault target must initially be running and unpaused")
            if definition["kind"] == "cache-churn":
                self.docker.run("exec", container, "python3", "--version")
            if definition["kind"] == "db-latency":
                exists = self.docker.run("exec", container, "python3", "-c",
                    "import os,sys; print(os.path.lexists(sys.argv[1]))", str(POLICY_PATH))
                if exists != "False":
                    raise RuntimeError("Database delay policy already exists; recover its experiment first")
            if definition['kind'] == 'cpu-budget':
                config = details['HostConfig']
                if config.get('NanoCpus', 0):
                    raise RuntimeError('CPU transfer case requires a frontend without a NanoCpus setting')
                self.state.update(original_cpu_period=config.get('CpuPeriod', 0) or 100000,
                                  original_cpu_quota=config.get('CpuQuota', 0) or -1,
                                  applied_cpu_period=100000, applied_cpu_quota=5000)
            self.state["container_id"] = container
        write_json(self.journal, self.state)

    def apply(self):
        # Save intent before the first mutation so partial injection is recoverable.
        self.state["application_started"] = True
        write_json(self.journal, self.state)
        kind, container = self.state["kind"], self.state.get("container_id")
        if kind == 'cpu-budget':
            # Start a detached lease before the resource mutation. A killed
            # runner leaves both a recovery journal and a bounded expiry.
            self.state['expires_unix'] = time.time() + self.state['duration'] + 60
            write_json(self.journal, self.state)
            subprocess.Popen([sys.executable, '-B', str(Path(__file__).with_name('cpu_lease.py')), str(self.journal.resolve())],
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
            self.docker.run('update', '--cpu-period', str(self.state['applied_cpu_period']),
                            '--cpu-quota', str(self.state['applied_cpu_quota']), container)
        elif kind == "db-latency":
            policy = {"token": self.state["token"], "delay_ms": 200,
                      "expires_unix": time.time() + self.state["duration"] + 60}
            self.docker.run("exec", container, "python3", "-c", INSTALL_DELAY_POLICY,
                            str(POLICY_PATH), self.state["token"], json.dumps(policy, allow_nan=False))
        elif kind == "cache-churn":
            self.docker.run("exec", "--detach", container, "python3", "-c", CACHE_CHURN_HELPER,
                            self.state["token"], str(self.state["duration"] + 60))
            for _ in range(20):
                ready = self.docker.run("exec", container, "python3", "-c",
                    "import os,sys; print(os.path.exists('/tmp/rca-experiment-' + sys.argv[1] + '.ready'))",
                    self.state["token"])
                if ready == "True":
                    break
                time.sleep(.1)
            else:
                raise RuntimeError("Cache churn worker did not become ready")

    def restore(self):
        if not self.state or self.state.get("cleanup_complete"):
            return
        if self.state["application_started"] and self.state.get("container_id"):
            container, kind = self.state["container_id"], self.state["kind"]
            details = self.docker.inspect(container)
            if kind == 'cpu-budget':
                config = details['HostConfig']
                current = (config.get('CpuPeriod', 0) or 100000, config.get('CpuQuota', 0) or -1)
                original = (self.state['original_cpu_period'], self.state['original_cpu_quota'])
                applied = (self.state['applied_cpu_period'], self.state['applied_cpu_quota'])
                if config.get('NanoCpus', 0) or current not in (original, applied):
                    raise RuntimeError('CPU budget changed externally; refusing to overwrite it')
                if current != original:
                    # Zero-valued Docker updates can be a no-op; -1 explicitly
                    # restores an unlimited CFS quota.
                    self.docker.run('update', '--cpu-period', str(original[0]), '--cpu-quota', str(original[1]), container)
                    restored = self.docker.inspect(container)['HostConfig']
                    if (restored.get('CpuPeriod', 0) or 100000, restored.get('CpuQuota', 0) or -1) != original:
                        raise RuntimeError('Original CPU budget was not restored')
            if kind == "db-latency":
                if not details["State"]["Running"] or details["State"]["Paused"]:
                    raise RuntimeError("Start the database hop before recovering its delay policy")
                self.docker.run("exec", container, "python3", "-c", REMOVE_DELAY_POLICY,
                                str(POLICY_PATH), self.state["token"])
            if kind == "cache-churn":
                if not details["State"]["Running"] or details["State"]["Paused"]:
                    raise RuntimeError("Start the profile service before recovering its cache worker")
                self.docker.run("exec", container, "python3", "-c", STOP_CACHE_WORKER, self.state["token"])
        self.state["cleanup_complete"] = True
        write_json(self.journal, self.state)
