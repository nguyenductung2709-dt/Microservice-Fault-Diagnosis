#!/usr/bin/env python3
"""Run one reversible local RCA case, or loop over the scenario catalog."""

import argparse
import concurrent.futures
import contextlib
import datetime
import fcntl
import json
import math
import os
from pathlib import Path
import secrets
import signal
import socket
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from agent_input import prepare_agent_input
from diagnostics import control_checks, diagnostic_checks, profile_observations, transfer_checks
from faults import CACHE_CHURN_HELPER, Docker, Fault, SCENARIOS, write_json
from telemetry import SERVICES, api, export


APP_ROOT = Path(__file__).resolve().parents[1] / "hotel-reservation"
HOTELS = "/hotels?inDate=2015-04-09&outDate=2015-04-10&lat=37.7867&lon=-122.4112&number=1"
DIAGNOSTIC_HOTELS = tuple("/hotels?" + urllib.parse.urlencode({
    "inDate": "2015-04-09", "outDate": "2015-04-10", "number": 1,
    "lat": 37.7835 + hotel_id / 500 * 3, "lon": -122.41 + hotel_id / 500 * 4,
}) for hotel_id in (12, 27, 42, 57, 72))


def utc(ns=None):
    return datetime.datetime.fromtimestamp((ns or time.time_ns()) / 1e9, datetime.timezone.utc).isoformat()


class Workload:
    def __init__(self, base, rps, timeout):
        self.base, self.rps, self.timeout = base, rps, timeout
        self.phase = "warmup"
        self.hotel_paths = (HOTELS,)
        self.hotel_sequence = 0
        self.hotel_weight = 5
        self.records = []
        self.lock = threading.Lock()
        self.stop_event = threading.Event()
        self.slots = threading.BoundedSemaphore(16)
        self.pool = concurrent.futures.ThreadPoolExecutor(max_workers=16)
        self.thread = threading.Thread(target=self.loop)

    def save(self, record):
        with self.lock:
            self.records.append(record)

    def request(self, route):
        started = time.time_ns()
        trace_id = secrets.token_hex(16)
        record = {"started_unix_ns": started, "phase": self.phase, "route": route,
                  "trace_id": trace_id, "status": 0, "error_type": "", "valid_response": False}
        fields = None
        if route == "/restaurants":
            fields = urllib.parse.urlencode({"username": os.getenv("RCA_USERNAME", "Cornell_30"),
                                             "password": os.getenv("RCA_PASSWORD", "0000000000"), "hotelId": "1"}).encode()
        path = route
        if route == "/hotels":
            with self.lock:
                path = self.hotel_paths[self.hotel_sequence % len(self.hotel_paths)]
                self.hotel_sequence += 1
        request = urllib.request.Request(self.base + path, data=fields,
            headers={"traceparent": f"00-{trace_id}-{secrets.token_hex(8)}-01"})
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                payload = json.load(response)
                record["status"] = response.status
                record["valid_response"] = bool(payload.get("features")) if route == "/hotels" else "attractionIds" in payload
        except urllib.error.HTTPError as error:
            record.update(status=error.code, error_type="http_error")
        except (TimeoutError, socket.timeout):
            record["error_type"] = "timeout"
        except urllib.error.URLError as error:
            record["error_type"] = "timeout" if isinstance(error.reason, (TimeoutError, socket.timeout)) else "connection_error"
        except (ValueError, OSError):
            record["error_type"] = "invalid_response"
        finally:
            record["duration_ms"] = round((time.time_ns() - started) / 1e6, 3)
            self.save(record)
            self.slots.release()

    def route_for(self, sequence):
        return '/hotels' if (sequence * self.hotel_weight) % 10 < self.hotel_weight else '/restaurants'

    def loop(self):
        sequence, due = 0, time.monotonic()
        while not self.stop_event.is_set():
            if self.stop_event.wait(max(0, due - time.monotonic())):
                break
            route = self.route_for(sequence)
            if self.slots.acquire(blocking=False):
                self.pool.submit(self.request, route)
            else:
                self.save({"started_unix_ns": time.time_ns(), "phase": self.phase, "route": route,
                           "trace_id": None, "status": 0, "error_type": "load_generator_saturated",
                           "valid_response": False, "duration_ms": 0})
            sequence += 1
            due = max(due + 1 / self.rps, time.monotonic())

    def start(self):
        self.thread.start()

    def stop(self):
        self.stop_event.set()
        if self.thread.ident is not None:
            self.thread.join()
        self.pool.shutdown(wait=True)


@contextlib.contextmanager
def project_lock(project, recovering=False):
    # flock is released even after SIGKILL. The last journal remains discoverable.
    path = Path("/tmp") / ("hotel-rca-" + project + ".lock")
    with path.open("a+") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise RuntimeError("Another experiment is running for this Compose project") from error
        handle.seek(0)
        previous = handle.read().strip()
        if previous and Path(previous).exists() and not recovering:
            state = json.loads(Path(previous).read_text())
            if not state.get("cleanup_complete"):
                raise RuntimeError("Recover the unfinished case first: " + str(Path(previous).parents[1]))
        yield handle


def preflight(endpoints):
    deadline = time.monotonic() + 45
    while True:
        targets = api(endpoints["prometheus"], "/api/v1/targets")["data"]["activeTargets"]
        health = {target["labels"]["instance"].split(":")[0]: target["health"] for target in targets
                  if target["labels"].get("job") == "hotel-reservation"}
        if all(health.get(service) == "up" for service in SERVICES):
            break
        if time.monotonic() >= deadline:
            raise RuntimeError("All ten Prometheus application targets must be up before a case: " + str(health))
        time.sleep(2)
    api(endpoints["loki"], "/loki/api/v1/labels")
    api(endpoints["jaeger"], "/api/services")


def phase_stats(records, phase):
    rows = [row for row in records if row["phase"] == phase]
    latencies = sorted(row["duration_ms"] for row in rows)
    successes = sum(row["status"] == 200 and row["valid_response"] for row in rows)
    return {"requests": len(rows), "success_rate": successes / len(rows) if rows else 0,
            "mean_ms": sum(latencies) / len(latencies) if latencies else None,
            "p99_ms": latencies[max(0, math.ceil(.99 * len(rows)) - 1)] if rows else None,
            "p95_ms": latencies[max(0, math.ceil(.95 * len(rows)) - 1)] if rows else None}


def wait_for_requests(base, timeout=90):
    """Scrape health can precede usable database connections after recreation."""
    probe = Workload(base, 1, 3)
    deadline, consecutive = time.monotonic() + timeout, 0
    try:
        while time.monotonic() < deadline:
            for route in ("/hotels", "/restaurants"):
                probe.slots.acquire()
                probe.request(route)
            healthy = all(row["status"] == 200 and row["valid_response"] for row in probe.records[-2:])
            consecutive = consecutive + 1 if healthy else 0
            if consecutive >= 3:
                return
            time.sleep(.5)
        raise RuntimeError("Application routes did not become ready; no fault was injected")
    finally:
        probe.stop()


def assess(scenario, phases, records, series, logs, traces, missing):
    stats = {name: phase_stats(records, name) for name in ("baseline", "incident", "recovery")}
    routes = sorted({row["route"] for row in records})
    route_stats = {route: {name: phase_stats([row for row in records if row["route"] == route], name)
                           for name in ("baseline", "incident", "recovery")} for route in routes}
    checks = {"baseline_healthy": stats["baseline"]["success_rate"] >= .95,
              "recovery_healthy": stats["recovery"]["success_rate"] >= .95,
              "generator_kept_up": not any(row["error_type"] == "load_generator_saturated" for row in records if row["phase"] in ("baseline", "incident", "recovery")),
              "metrics_exported": bool(series), "logs_exported": bool(logs), "traces_exported": bool(traces),
              "trace_coverage": len(traces) / (len(traces) + len(missing)) >= .9 if traces or missing else False}
    def values(name, service, window="incident"):
        bounds = phases.get(window, {})
        return [float(value) for item in series
                if item["metric"].get("__name__") == name and
                item["metric"].get("service_name", item["metric"].get("instance", "").split(":")[0]) == service
                for timestamp, value in item["values"] if bounds.get("start_unix_ns", 0) / 1e9 <= timestamp <= bounds.get("end_unix_ns", 0) / 1e9]

    for window in ("baseline", "recovery"):
        checks[window + "_scrape_coverage"] = all(1 in values("up", service, window) for service in SERVICES)

    if scenario == "healthy":
        checks["control_healthy"] = stats["incident"]["success_rate"] >= .95
        checks.update(control_checks(route_stats))
    profile = None
    definition = SCENARIOS[scenario]
    profile_case = definition['target'] in ('profile', 'profile-db-hop')
    if scenario != 'healthy' and not profile_case and all(phase in phases for phase in ('baseline', 'incident', 'recovery')):
        available = all(len(samples := values('up', service)) >= 2 and all(value == 1 for value in samples) for service in SERVICES)
        checks.update(transfer_checks(scenario, phases, stats, route_stats, series, available,
                                      definition.get('params'), definition.get('decoy')))
    elif profile_case and all(phase in phases for phase in ("baseline", "incident", "recovery")):
        profile = profile_observations(phases, logs, traces)
        available = all(len(samples := values("up", service)) >= 2 and all(value == 1 for value in samples)
                        for service in SERVICES)
        checks.update(diagnostic_checks(scenario, profile, route_stats, available))
    elif scenario != "healthy":
        checks["phases_complete"] = False
    return {"passed": all(checks.values()), "checks": checks, "http": stats,
            "http_by_route": route_stats,
            "profile": profile,
            "log_entries": len(logs), "traces": len(traces), "missing_traces": len(missing)}


def check_testbed(docker, endpoints):
    details = docker.inspect(docker.container("profile"))
    environment = dict(entry.split("=", 1) for entry in details["Config"].get("Env", []) if "=" in entry)
    if environment.get("PROFILE_CACHE_TTL_SECONDS") != "2":
        raise RuntimeError("Diagnostic cases require the rebuilt profile service with PROFILE_CACHE_TTL_SECONDS=2; "
                           "start it using the repository docker-compose.yml")
    database = docker.inspect(docker.container("mongodb-profile"))
    if (database["HostConfig"].get("NanoCpus") != 150000000
            or environment.get("PROFILE_MONGO_ADDRESS") != "profile-db-hop:27017"):
        raise RuntimeError("Diagnostic cases require the shared database budget and network hop in docker-compose.yml")
    hop = docker.inspect(docker.container("profile-db-hop"))
    hop_environment = dict(entry.split("=", 1) for entry in hop["Config"].get("Env", []) if "=" in entry)
    if not hop["State"]["Running"] or hop_environment.get("RESPONSE_DELAY_MS") != "20":
        raise RuntimeError("Diagnostic cases require the running shared 20ms database hop")
    rate = docker.inspect(docker.container("rate"))
    rate_environment = dict(entry.split("=", 1) for entry in rate["Config"].get("Env", []) if "=" in entry)
    rate_hop = docker.inspect(docker.container("rate-memc-hop"))
    rate_hop_environment = dict(entry.split("=", 1) for entry in rate_hop["Config"].get("Env", []) if "=" in entry)
    rate_db = docker.inspect(docker.container("rate-db-hop"))
    rate_db_environment = dict(entry.split("=", 1) for entry in rate_db["Config"].get("Env", []) if "=" in entry)
    if (rate_environment.get("RATE_MEMC_ADDRESS") != "rate-memc-hop:11211" or not rate_hop["State"]["Running"]
            or rate_hop_environment.get("RESPONSE_DELAY_MS") != "0"
            or rate_environment.get("RATE_MONGO_ADDRESS") != "rate-db-hop:27017" or not rate_db["State"]["Running"]
            or rate_db_environment.get("RESPONSE_DELAY_MS") != "20"):
        raise RuntimeError("Cases require the rebuilt rate service behind running rate-memc-hop and rate-db-hop in docker-compose.yml")
    print("Checking diagnostic testbed request readiness...", flush=True)
    wait_for_requests(endpoints["frontend"])


def run_case(docker, endpoints, scenario, args, lock):
    preflight(endpoints)
    check_testbed(docker, endpoints)
    case_id = secrets.token_hex(12)
    case = args.output / (datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ-") + case_id)
    observations, control = case / "agent_input", case / "control"
    observations.mkdir(parents=True)
    fault = Fault(docker, control / "recovery.json")
    fault.prepare(scenario, case_id, args.phase_seconds)
    lock.seek(0)
    lock.truncate()
    lock.write(str(fault.journal.resolve()))
    lock.flush()
    workload = Workload(endpoints["frontend"], args.rps, args.request_timeout)
    workload.hotel_paths = DIAGNOSTIC_HOTELS
    phases, error, cleanup_error = {}, None, None
    print(f"{scenario}: {case}", flush=True)
    def phase(name, duration, action=None):
        workload.phase = name
        if SCENARIOS[scenario]['kind'] == 'traffic-mix':
            workload.hotel_weight = 8 if name == 'incident' else 2
        phases[name] = {"start_unix_ns": time.time_ns()}
        print(f"  {utc()} {name} ({duration:g}s)", flush=True)
        try:
            if action:
                action()
                phases[name]["action_completed_unix_ns"] = time.time_ns()
            deadline = time.monotonic() + duration
            while time.monotonic() < deadline:
                time.sleep(min(.2, max(0, deadline - time.monotonic())))
        finally:
            phases[name]["end_unix_ns"] = time.time_ns()

    run_started = time.time_ns()
    try:
        # Discard seeded entries written before the finite-TTL configuration.
        docker.run("exec", docker.container("profile"), "python3", "-c", CACHE_CHURN_HELPER,
                   case_id + "-warmup", ".1")
        workload.start()
        phase("warmup", args.warmup_seconds)
        if phase_stats(workload.records, "warmup")["success_rate"] < .95:
            raise RuntimeError("Warm-up failed; verify seed dates, demo credentials, and service health")
        phase("baseline", getattr(args, "baseline_seconds", None) if getattr(args, "baseline_seconds", None) is not None else args.phase_seconds)
        if phase_stats(workload.records, "baseline")["success_rate"] < .95:
            raise RuntimeError("Baseline is unhealthy; no fault was injected")
        phase("incident", args.phase_seconds, fault.apply)
        phase("recovery", getattr(args, "recovery_seconds", None) if getattr(args, "recovery_seconds", None) is not None else args.phase_seconds, fault.restore)
    except BaseException as failure:
        error = failure
    finally:
        try:
            fault.restore()
        except BaseException as failure:
            cleanup_error = failure
        finally:
            workload.stop()
    end_ns = time.time_ns()
    start_ns = phases.get("baseline", phases.get("warmup", {"start_unix_ns": run_started}))["start_unix_ns"]
    quality = {"passed": False, "error": "Export did not complete"}
    truth = {"scenario": scenario, **SCENARIOS[scenario], "case_id": case_id,
             "split": getattr(args, "split_override", None) or SCENARIOS[scenario]["split"],
             "start_unix_ns": start_ns, "end_unix_ns": end_ns, "phases": phases,
             "workload": {"rps": args.rps, "request_timeout_seconds": args.request_timeout,
                          "diagnostic_testbed": {"profile_cache_ttl_seconds": 2, "database_cpu_cores": .15,
                                                 "database_response_chunk_delay_ms": 20},
                          "hotel_queries": list(DIAGNOSTIC_HOTELS),
                          "routes": ["GET /hotels", "POST /restaurants"], "writes_bookings": False},
             "execution_error": str(error) if error else None,
             "cleanup_error": str(cleanup_error) if cleanup_error else None,
             "status": "aborted" if error or cleanup_error else "exporting", "validation": quality}
    write_json(control / "ground_truth.json", truth)
    try:
        series, logs, traces, missing = export(endpoints, docker.project, start_ns, end_ns,
                                               workload.records, observations, args.settle_seconds)
        prepare_agent_input(observations, start_ns, end_ns, workload.records)
        quality = assess(scenario, phases, workload.records, series, logs, traces, missing)
        quality["checks"]["cleanup_complete"] = bool(fault.state.get("cleanup_complete"))
        quality["passed"] = quality["passed"] and all(quality["checks"].values()) and not error and not cleanup_error
    except Exception as failure:
        quality["error"] = str(failure)
    truth["validation"] = quality
    truth["status"] = "aborted" if error or cleanup_error else ("completed" if quality["passed"] else "failed")
    write_json(control / "ground_truth.json", truth)
    print(f"  {'PASS' if quality['passed'] else 'FAIL'}: {json.dumps(quality.get('checks', quality))}", flush=True)
    if quality.get("profile"):
        for phase_name in ("baseline", "incident", "recovery"):
            observed = quality["profile"][phase_name]
            hotel = quality["http_by_route"].get("/hotels", {}).get(phase_name, {})
            print(f"  {phase_name}: hotel mean={hotel.get('mean_ms')}ms p95={hotel.get('p95_ms')}ms p99={hotel.get('p99_ms')}ms; "
                  f"cache miss fraction={observed['cache_miss_fraction']}; "
                  f"DB reads/lookup={observed['database_reads_per_lookup']}; "
                  f"DB p95={observed['database_read_duration']['p95_ms']}ms", flush=True)
    if cleanup_error:
        raise RuntimeError(f"Cleanup failed. Run recover for {case}: {cleanup_error}")
    if isinstance(error, (KeyboardInterrupt, SystemExit)):
        raise KeyboardInterrupt
    return quality["passed"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", help="Existing Docker Compose project")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list")
    run = commands.add_parser("run")
    selection = run.add_mutually_exclusive_group(required=True)
    selection.add_argument("--scenario", choices=SCENARIOS)
    selection.add_argument("--all", action="store_true", help="Run every scenario in the catalog")
    selection.add_argument("--split", choices=("dev", "test"), help="Run every scenario in one fixed split")
    run.add_argument("--repeat", type=int, default=1)
    run.add_argument("--split-override", help="Record cases under another split label, e.g. test-v2 for a second test collection")
    run.add_argument("--quick", action="store_true", help="20-second phases for smoke validation")
    run.add_argument("--phase-seconds", type=float)
    run.add_argument("--baseline-seconds", type=float, help="Override baseline duration to test unequal phase timing")
    run.add_argument("--recovery-seconds", type=float, help="Override recovery duration")
    run.add_argument("--warmup-seconds", type=float)
    run.add_argument("--rps", type=float, help="Total requests/second (default: the scenario's rate, else 60)")
    run.add_argument("--request-timeout", type=float, default=3)
    run.add_argument("--settle-seconds", type=float, default=10)
    run.add_argument("--output", type=Path, default=Path(__file__).resolve().parent / "artifacts")
    recover = commands.add_parser("recover")
    recover.add_argument("case", type=Path)
    args = parser.parse_args()
    if args.command == "list":
        for name, definition in SCENARIOS.items():
            print(f"{name:27} {definition['split']:5} {definition['title']}")
        return 0
    docker = Docker(APP_ROOT, args.project)
    with project_lock(docker.project, recovering=args.command == "recover") as lock:
        if args.command == "recover":
            fault = Fault(docker, args.case / "control" / "recovery.json")
            if not fault.state or fault.state["project"] != docker.project:
                raise RuntimeError("Recovery journal does not match the selected project")
            fault.restore()
            print("Recovery complete", flush=True)
            return 0
        args.phase_seconds = args.phase_seconds if args.phase_seconds is not None else (20 if args.quick else 120)
        args.warmup_seconds = args.warmup_seconds if args.warmup_seconds is not None else (10 if args.quick else 20)
        if not all(math.isfinite(value) for value in (args.phase_seconds, args.warmup_seconds, args.rps or 60, args.request_timeout, args.settle_seconds)) or args.phase_seconds < 20 or args.warmup_seconds < 5 or (args.rps or 60) <= 0 or args.request_timeout <= 0 or args.repeat < 1 or args.settle_seconds < 0:
            raise RuntimeError("Use phases >=20s, warm-up >=5s, positive RPS/timeout/repetitions, and nonnegative settle time")
        if any(value is not None and (not math.isfinite(value) or value < 20) for value in (args.baseline_seconds, args.recovery_seconds)):
            raise RuntimeError('Baseline/recovery overrides must be finite and >=20s')
        args.output = args.output.resolve()
        endpoints = {name: docker.url(name, port) for name, port in
                     [("frontend", 5000), ("prometheus", 9090), ("loki", 3100), ("jaeger", 16686)]}
        success = True
        for _ in range(args.repeat):
            selected = (list(SCENARIOS) if args.all else [n for n, d in SCENARIOS.items() if d['split'] == args.split]
                        if args.split else [args.scenario])
            requested_rps = args.rps
            for scenario in selected:
                args.rps = requested_rps or SCENARIOS[scenario].get('rps', 60)
                success = run_case(docker, endpoints, scenario, args, lock) and success
        return 0 if success else 1


if __name__ == "__main__":
    def terminate(_signal, _frame):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, terminate)
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print("Interrupted; cleanup attempted. Use recover if its journal is unfinished.", file=sys.stderr)
        raise SystemExit(130)
    except Exception as error:
        print(str(error), file=sys.stderr)
        raise SystemExit(1)
