import copy
import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from agent_input import investigation_prompt, prepare_agent_input
from faults import Fault, SCENARIOS
from run import Workload, run_case
from telemetry import SERVICES, collect_logs


class FakeDocker:
    project = "test"
    base = ["compose"]

    def __init__(self, fail=None, quota=0):
        self.fail = fail
        self.calls = []
        self.details = {"State": {"Running": True, "Paused": False},
                        "HostConfig": {"NanoCpus": 0, "CpuQuota": quota, "CpuPeriod": 0},
                        "NetworkSettings": {"Networks": {"test": {"IPAddress": "127.0.0.2"}}}}

    def container(self, _service):
        return "owned-container"

    def inspect(self, _container):
        return copy.deepcopy(self.details)

    def run(self, *args):
        self.calls.append(args)
        if args[0] == "pause":
            self.details["State"]["Paused"] = True
        elif args[0] == "unpause":
            self.details["State"]["Paused"] = False
        elif args[0] == "stop":
            self.details["State"]["Running"] = False
        elif args[0] == "start":
            self.details["State"]["Running"] = True
        elif args[0] == "update":
            self.details["HostConfig"]["CpuQuota"] = int(args[2])
        if self.fail and self.fail(args):
            raise RuntimeError("injected command failure")
        return "max 100000" if args[-1] == "/sys/fs/cgroup/cpu.max" else ""


class RecoveryTests(unittest.TestCase):
    def test_partial_pause_and_stop_are_recoverable_from_disk(self):
        for scenario, operation in [("rate-service-stall", "pause"), ("profile-cache-outage", "stop")]:
            with self.subTest(scenario=scenario), tempfile.TemporaryDirectory() as directory:
                docker = FakeDocker(fail=lambda args: args[0] == operation)
                path = Path(directory) / "recovery.json"
                fault = Fault(docker, path)
                fault.prepare(scenario, "token", 20)
                with self.assertRaises(RuntimeError):
                    fault.apply()
                self.assertTrue(json.loads(path.read_text())["application_started"])
                docker.fail = None
                resumed = Fault(docker, path)
                resumed.restore()
                self.assertTrue(docker.details["State"]["Running"])
                self.assertFalse(docker.details["State"]["Paused"])
                count = len(docker.calls)
                resumed.restore()
                self.assertEqual(count, len(docker.calls), "cleanup must be idempotent")
                self.assertTrue(json.loads(path.read_text())["cleanup_complete"])

    def test_cpu_quota_is_removed_when_helper_launch_fails(self):
        with tempfile.TemporaryDirectory() as directory:
            docker = FakeDocker(fail=lambda args: "--detach" in args)
            fault = Fault(docker, Path(directory) / "recovery.json")
            fault.prepare("frontend-cpu-contention", "token", 20)
            with self.assertRaises(RuntimeError):
                fault.apply()
            self.assertEqual(docker.details["HostConfig"]["CpuQuota"], 25000)
            docker.fail = None
            fault.restore()
            self.assertEqual(docker.details["HostConfig"]["CpuQuota"], -1)

    def test_existing_cpu_limits_are_preserved(self):
        with tempfile.TemporaryDirectory() as directory:
            docker = FakeDocker(quota=50000)
            fault = Fault(docker, Path(directory) / "recovery.json")
            with self.assertRaisesRegex(RuntimeError, "initially unlimited"):
                fault.prepare("frontend-cpu-contention", "token", 20)
            self.assertEqual(docker.details["HostConfig"]["CpuQuota"], 50000)
            self.assertEqual(docker.calls, [])

    def test_interrupted_case_unpauses_target_before_returning(self):
        class FakeWorkload:
            def __init__(self, *_args):
                self.phase = "warmup"
                self.records = [{"phase": phase, "status": 200, "valid_response": True,
                                 "duration_ms": 1, "error_type": ""} for phase in ("warmup", "baseline")]
            def start(self):
                pass
            def stop(self):
                pass

        original = Fault.apply

        def interrupt_after_pause(fault):
            original(fault)
            raise KeyboardInterrupt

        with tempfile.TemporaryDirectory() as directory:
            docker = FakeDocker()
            args = SimpleNamespace(output=Path(directory), rps=2, request_timeout=3,
                                   phase_seconds=0, warmup_seconds=0, settle_seconds=0)
            with patch("run.preflight", return_value={}), patch("run.Workload", FakeWorkload), \
                 patch.object(Fault, "apply", interrupt_after_pause), \
                 patch("run.export", return_value=([], [], [], [])), \
                 contextlib.redirect_stdout(io.StringIO()):
                with self.assertRaises(KeyboardInterrupt):
                    run_case(docker, {"frontend": "http://example.test"}, "rate-service-stall", args, io.StringIO())
            self.assertFalse(docker.details["State"]["Paused"])
            journal = next(Path(directory).glob("*/control/recovery.json"))
            self.assertTrue(json.loads(journal.read_text())["cleanup_complete"])


class ExportTests(unittest.TestCase):
    def test_log_pagination_keeps_identical_boundary_events(self):
        rows = [(1, "a"), (2, "b"), (2, "b"), (3, "c"), (10, "d")]

        def fetch(start, end, limit):
            selected = [(str(ts), line) for ts, line in rows if start <= ts <= end][:limit]
            return {"status": "success", "data": {"result": [{"stream": {"service_name": "test"}, "values": selected}]}}

        logs = collect_logs(fetch, 1, 10, limit=3)
        self.assertEqual([(int(row["timestamp_unix_ns"]), row["line"]) for row in logs], rows)

    def test_dense_boundary_is_reported_instead_of_silently_truncated(self):
        def fetch(_start, _end, limit):
            return {"status": "success", "data": {"result": [{"stream": {}, "values": [["5", "same"]] * limit}]}}
        with self.assertRaisesRegex(RuntimeError, "completeness"):
            collect_logs(fetch, 1, 10, limit=3)

    def test_workload_keeps_results_in_memory_without_credentials(self):
        class Response:
            status = 200
            def __enter__(self):
                return self
            def __exit__(self, *_args):
                return False
            def read(self, *_args):
                return b'{"attractionIds":[]}'

        workload = Workload("http://example.test", 2, 3)
        workload.slots.acquire()
        with patch.dict("os.environ", {"RCA_USERNAME": "private-user", "RCA_PASSWORD": "private-secret"}), patch("urllib.request.urlopen", return_value=Response()):
            workload.request("/restaurants")
        workload.stop()
        contents = json.dumps(workload.records)
        self.assertNotIn("private-user", contents)
        self.assertNotIn("private-secret", contents)
        self.assertEqual(workload.records[0]["status"], 200)
        self.assertTrue(workload.records[0]["valid_response"])


class AgentInputTests(unittest.TestCase):
    def records(self, failed=False, slow=False):
        return [{"route": "/hotels", "phase": phase, "started_unix_ns": started,
                 "status": 0 if failed and phase == "incident" else 200,
                 "valid_response": not (failed and phase == "incident"),
                 "duration_ms": 80 if slow and phase == "incident" else 20,
                 "private_marker": "private-request-record"}
                for phase, started in (("baseline", 10_000_000_000), ("incident", 80_000_000_000))]

    def test_prompt_uses_in_memory_observations_without_exporting_private_records(self):
        with tempfile.TemporaryDirectory() as directory:
            bundle = Path(directory) / "agent_input"
            bundle.mkdir()
            original = {}
            for name in ("metrics.json", "logs.json", "traces.json"):
                original[name] = json.dumps({"evidence": name}).encode()
                (bundle / name).write_bytes(original[name])
            prepare_agent_input(bundle, 0, 180_000_000_000, self.records(failed=True))
            self.assertEqual({path.name for path in bundle.iterdir()},
                             {"prompt.md", "metrics.json", "logs.json", "traces.json"})
            for name, content in original.items():
                self.assertEqual((bundle / name).read_bytes(), content)
            prompt = (bundle / "prompt.md").read_text()
            self.assertIn("around 1970-01-01T00:02+00:00", prompt)
            self.assertIn("`/hotels` failed", prompt)
            for private in ("private-request-record", "baseline", "recovery", "ground_truth", "Docker", "rate-service-stall"):
                self.assertNotIn(private, prompt)
            self.assertEqual(list(Path(directory).iterdir()), [bundle])

    def test_prompts_allow_healthy_result_and_report_latency_without_naming_a_cause(self):
        prompt = investigation_prompt(0, 180_000_000_000, self.records())
        self.assertIn("Check whether requests show errors or unusual latency", prompt)
        self.assertIn("If the observations do not support an incident, say so", prompt)
        slow_prompt = investigation_prompt(0, 180_000_000_000, self.records(slow=True))
        self.assertIn("appeared slower", slow_prompt)
        for word in ("CPU", "quota", "injected", "baseline", "recovery"):
            self.assertNotIn(word, slow_prompt)

    def test_missing_evidence_does_not_publish_a_prompt(self):
        with tempfile.TemporaryDirectory() as directory:
            bundle = Path(directory)
            (bundle / "metrics.json").write_text("{}")
            (bundle / "logs.json").write_text("{}")
            with self.assertRaises(FileNotFoundError):
                prepare_agent_input(bundle, 0, 180_000_000_000, self.records())
            self.assertFalse((bundle / "prompt.md").exists())

    def test_approximate_report_time_stays_within_short_observation_windows(self):
        import datetime
        for offset_seconds in range(60):
            start = offset_seconds * 1_000_000_000
            end = start + 60_000_000_000
            prompt = investigation_prompt(start, end, [])
            reported = prompt.split("around ", 1)[1].split(" (", 1)[0]
            timestamp = datetime.datetime.fromisoformat(reported).timestamp() * 1e9
            self.assertTrue(start <= timestamp <= end, reported)


class RunnerTests(unittest.TestCase):
    class StaticWorkload(Workload):
        def start(self):
            for phase in ("warmup", "baseline", "incident", "recovery"):
                self.save({"route": "/hotels", "phase": phase, "started_unix_ns": 0,
                           "status": 200, "valid_response": True, "duration_ms": 1, "error_type": ""})

    def fake_export(self, _endpoints, _project, _start, _end, _requests, output, _settle):
        self.assertEqual(output.name, "agent_input")
        self.assertEqual(list(output.iterdir()), [])
        control = output.parent / "control"
        self.assertEqual({p.name for p in control.iterdir()}, {"ground_truth.json", "recovery.json"})
        truth = json.loads((control / "ground_truth.json").read_text())
        values = [[(bounds["start_unix_ns"] + bounds["end_unix_ns"]) / 2e9, "1"]
                  for name, bounds in truth["phases"].items() if name in ("baseline", "recovery")]
        series = [{"metric": {"__name__": "up", "instance": service + ":9464"}, "values": values} for service in SERVICES]
        logs = [{"timestamp_unix_ns": str(truth["phases"]["incident"]["start_unix_ns"]), "line": "{}"}]
        traces = [{"traceID": "test-trace"}]
        for name, payload in (("metrics.json", {"response": {"data": {"result": series}}}),
                              ("logs.json", {"entries": logs}), ("traces.json", {"data": traces})):
            (output / name).write_text(json.dumps(payload))
        return series, logs, traces, []

    def execute(self, output, export):
        args = SimpleNamespace(output=output, rps=2, request_timeout=3,
                               phase_seconds=0, warmup_seconds=0, settle_seconds=0)
        with patch("run.preflight"), patch("run.Workload", self.StaticWorkload), \
             patch("run.export", side_effect=export), contextlib.redirect_stdout(io.StringIO()):
            return run_case(FakeDocker(), {"frontend": "http://example.test"}, "healthy", args, io.StringIO())

    def test_successful_run_has_six_files_and_consolidated_ground_truth(self):
        with tempfile.TemporaryDirectory() as directory:
            self.assertTrue(self.execute(Path(directory), self.fake_export))
            case = next(Path(directory).iterdir())
            files = {str(path.relative_to(case)) for path in case.rglob("*") if path.is_file()}
            self.assertEqual(files, {"agent_input/prompt.md", "agent_input/metrics.json", "agent_input/logs.json",
                                     "agent_input/traces.json", "control/ground_truth.json", "control/recovery.json"})
            truth = json.loads((case / "control" / "ground_truth.json").read_text())
            self.assertEqual(truth["status"], "completed")
            self.assertEqual(truth["expected_diagnosis"], SCENARIOS["healthy"]["expected_diagnosis"])
            self.assertTrue(truth["validation"]["passed"])
            self.assertTrue(all(truth["validation"]["checks"].values()))
            self.assertEqual(truth["validation"]["http"]["baseline"]["success_rate"], 1)
            self.assertEqual(set(truth["phases"]), {"warmup", "baseline", "incident", "recovery"})
            self.assertEqual(truth["workload"]["rps"], 2)
            journal = json.loads((case / "control" / "recovery.json").read_text())
            self.assertTrue(journal["cleanup_complete"])
            self.assertNotIn("expected_diagnosis", journal)

    def test_export_failure_is_recorded_after_cleanup(self):
        with tempfile.TemporaryDirectory() as directory:
            def fail_export(*_args):
                raise RuntimeError("backend export unavailable")
            self.assertFalse(self.execute(Path(directory), fail_export))
            case = next(Path(directory).iterdir())
            truth = json.loads((case / "control" / "ground_truth.json").read_text())
            self.assertEqual(truth["status"], "failed")
            self.assertFalse(truth["validation"]["passed"])
            self.assertIn("backend export unavailable", truth["validation"]["error"])
            self.assertTrue(json.loads((case / "control" / "recovery.json").read_text())["cleanup_complete"])
            self.assertFalse((case / "agent_input" / "prompt.md").exists())


if __name__ == "__main__":
    unittest.main()
