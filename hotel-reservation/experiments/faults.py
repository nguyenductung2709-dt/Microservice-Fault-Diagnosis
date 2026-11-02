"""Reversible Docker faults; journals are private evaluation/control data."""

import json
import subprocess
from pathlib import Path


SCENARIOS = {
    "healthy": {
        "title": "Healthy control", "kind": "none", "target": None,
        "expected_diagnosis": {
            "conclusion": "No incident supported in the observed workload.",
            "evidence_to_check": ["Successful requests, available service targets, and normal request traces."],
            "limitations": ["Do not infer that unexercised endpoints or the entire system are healthy."],
        },
    },
    "profile-cache-outage": {
        "title": "Profile cache unavailable", "kind": "stop", "target": "memcached-profile",
        "expected_diagnosis": {
            "conclusion": "Profile cache unavailable; profile attempts a MongoDB fallback.",
            "evidence_to_check": [
                "Profile dependency errors name memcached-profile.",
                "Fallback logs and MongoDB reads appear in traces.",
                "Qualify hotel-search impact using observed errors and latency.",
            ],
            "limitations": ["Fallback can succeed; do not assume every request fails or that MongoDB is down."],
        },
    },
    "rate-service-stall": {
        "title": "Rate service stalled", "kind": "pause", "target": "rate",
        "expected_diagnosis": {
            "conclusion": "Rate service unavailable or unresponsive, disrupting hotel searches.",
            "evidence_to_check": [
                "The rate scrape target becomes unavailable.",
                "Hotel requests fail or time out, with downstream errors in search/frontend.",
                "Restaurant requests provide a healthy comparison route.",
            ],
            "limitations": ["Application telemetry alone cannot distinguish a Docker pause from a network failure."],
        },
    },
    "attractions-db-outage": {
        "title": "Attractions database unavailable", "kind": "stop", "target": "mongodb-attractions",
        "expected_diagnosis": {
            "conclusion": "Attractions database unavailable, disrupting restaurant lookups.",
            "evidence_to_check": [
                "Attractions dependency errors and failing MongoDB spans name mongodb-attractions.",
                "Restaurant requests fail or time out while hotel searches remain healthy.",
                "The attractions application remains scrapeable despite database failures.",
            ],
            "limitations": ["Distinguish the running attractions application from its unavailable database."],
        },
    },
    "frontend-cpu-contention": {
        "title": "Frontend CPU contention", "kind": "cpu", "target": "frontend",
        "expected_diagnosis": {
            "conclusion": "Frontend container CPU throttling under a temporary CPU limit.",
            "evidence_to_check": [
                "Frontend cgroup_cpu_limit_cores reports 0.25 and CPU throttling counters increase.",
                "Compare request latency and availability with the surrounding observations.",
            ],
            "limitations": [
                "Do not require HTTP failures or assume both routes slow down.",
                "Cgroup CPU includes other processes; the evidence does not establish a Go application hot loop.",
            ],
        },
    },
}


def write_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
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


CPU_HELPER = r'''
import os, sys, time
token, duration = sys.argv[1], float(sys.argv[2])
prefix = '/tmp/rca-experiment-' + token
open(prefix + '.pid', 'w').write(str(os.getpid()))
deadline = time.monotonic() + duration
try:
    while time.monotonic() < deadline and not os.path.exists(prefix + '.stop'):
        sum(i * i for i in range(20000))
finally:
    if os.path.exists(prefix + '.pid'):
        os.unlink(prefix + '.pid')
'''

STOP_CPU_HELPER = r'''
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
for suffix in ('.pid', '.stop'):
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
            resources = details["HostConfig"]
            if definition["kind"] == "cpu" and (resources.get("NanoCpus", 0) or resources.get("CpuQuota", 0) > 0):
                raise RuntimeError("CPU case requires an initially unlimited CPU quota; custom limits are preserved by refusing this case")
            if definition["kind"] == "cpu":
                self.docker.run("exec", container, "python3", "--version")
                if not self.docker.run("exec", container, "cat", "/sys/fs/cgroup/cpu.max").startswith("max "):
                    raise RuntimeError("CPU case requires cgroup v2 with an unlimited initial quota")
            self.state.update(container_id=container, cpu_quota=resources.get("CpuQuota", 0),
                              cpu_period=resources.get("CpuPeriod", 0),
                              original_ips={name: network["IPAddress"] for name, network in details["NetworkSettings"]["Networks"].items()})
        write_json(self.journal, self.state)

    def apply(self):
        # Save intent before the first mutation so partial injection is recoverable.
        self.state["application_started"] = True
        write_json(self.journal, self.state)
        kind, container = self.state["kind"], self.state.get("container_id")
        if kind == "stop":
            self.docker.run("stop", "--time", "15", container)
            if self.docker.inspect(container)["State"]["Running"]:
                raise RuntimeError("Stop fault did not take effect")
        elif kind == "pause":
            self.docker.run("pause", container)
            if not self.docker.inspect(container)["State"]["Paused"]:
                raise RuntimeError("Pause fault did not take effect")
        elif kind == "cpu":
            period = self.state["cpu_period"] or 100000
            self.docker.run("update", "--cpu-quota", str(period // 4), container)
            self.docker.run("exec", "--detach", container, "python3", "-c", CPU_HELPER,
                            self.state["token"], str(self.state["duration"] + 60))

    def restore(self):
        if not self.state or self.state.get("cleanup_complete"):
            return
        if self.state["application_started"] and self.state.get("container_id"):
            container, kind = self.state["container_id"], self.state["kind"]
            details = self.docker.inspect(container)
            if kind == "cpu":
                # Docker ignores --cpus=0. An explicit -1 removes CPUQuota.
                self.docker.run("update", "--cpu-quota", "-1", container)
                if details["State"]["Running"]:
                    self.docker.run("exec", container, "python3", "-c", STOP_CPU_HELPER, self.state["token"])
            if details["State"]["Paused"]:
                self.docker.run("unpause", container)
            if not details["State"]["Running"]:
                self.docker.run("start", container)
            restored = self.docker.inspect(container)
            if not restored["State"]["Running"] or restored["State"]["Paused"]:
                raise RuntimeError("Container did not recover")
            if kind == "cpu" and restored["HostConfig"].get("CpuQuota", 0) > 0:
                raise RuntimeError("Temporary CPU quota was not removed")
            current_ips = {name: network["IPAddress"] for name, network in restored["NetworkSettings"]["Networks"].items()}
            if self.state["target"] == "memcached-profile" and current_ips != self.state["original_ips"]:
                self.docker.run(*self.docker.base, "restart", "profile")
                self.state["cache_client_refresh"] = True
        self.state["cleanup_complete"] = True
        write_json(self.journal, self.state)
