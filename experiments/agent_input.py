"""Prepare standalone investigation inputs without experiment bookkeeping."""

import datetime
import json
import math
from pathlib import Path


EVIDENCE_FILES = ("metrics.json", "logs.json", "traces.json")


def investigation_prompt(start, end, records):
    def timestamp(ns, timespec="seconds"):
        return datetime.datetime.fromtimestamp(ns / 1e9, datetime.timezone.utc).isoformat(timespec=timespec)

    # A rough report time, not the fault's injection or recovery timestamps.
    minute_ns = 60_000_000_000
    midpoint = (start + end) // 2
    reported = timestamp((midpoint + minute_ns // 2) // minute_ns * minute_ns, timespec="minutes")
    symptoms = []
    routes = sorted({row["route"] for row in records if start <= row["started_unix_ns"] <= end})
    for route in routes:
        samples = {phase: [row for row in records if row["route"] == route and row["phase"] == phase
                           and start <= row["started_unix_ns"] <= end]
                   for phase in ("baseline", "incident")}
        incident = samples["incident"]
        if not incident:
            continue
        failed = sum(row["status"] != 200 or not row["valid_response"] for row in incident)
        if failed / len(incident) > .05:
            symptoms.append(f"Some requests to `{route}` failed or did not complete within the client timeout.")
            continue

        def p95(rows):
            values = sorted(row["duration_ms"] for row in rows)
            return values[math.ceil(.95 * len(values)) - 1] if values else None

        before, during = p95(samples["baseline"]), p95(incident)
        before_mean = sum(row["duration_ms"] for row in samples["baseline"]) / len(samples["baseline"]) if samples["baseline"] else None
        during_mean = sum(row["duration_ms"] for row in incident) / len(incident)
        if before is not None and ((during > before * 1.5 and during - before > 10)
                                   or (during_mean > before_mean * 1.3 and during_mean - before_mean > 2)):
            symptoms.append(f"Requests to `{route}` appeared slower than earlier requests.")
        elif len(samples["baseline"]) >= 100 and len(incident) >= 100:
            def p99(rows):
                values = sorted(row["duration_ms"] for row in rows)
                return values[math.ceil(.99 * len(values)) - 1]
            before_tail, during_tail = p99(samples["baseline"]), p99(incident)
            if during_tail > before_tail * 1.5 and during_tail - before_tail > 20:
                symptoms.append(f"A small fraction of requests to `{route}` took unusually long compared with earlier requests.")

    report = " ".join(symptoms) if symptoms else "Check whether requests show errors or unusual latency."
    return (
        f"Investigate application behavior around {reported} (approximate UTC time).\n\n"
        f"{report}\n\n"
        f"Available observations cover {timestamp(start)} through {timestamp(end)}. "
        "Query metrics, logs, and traces from the monitoring backends. "
        "Use traces to establish service dependencies.\n\n"
        "Explain whether an incident is supported, the likely cause and affected services, "
        "and the evidence with timestamps, metric names, log events, or trace IDs. "
        "State your confidence, alternatives, and anything the evidence cannot establish. "
        "If the observations do not support an incident, say so.\n"
    )


def prepare_agent_input(destination, start_ns, end_ns, records):
    destination = Path(destination)
    for name in EVIDENCE_FILES:
        if not any((destination / candidate).is_file() for candidate in (name, name + ".gz")):
            raise FileNotFoundError(f"Missing exported evidence: {destination / name}")
    # Use in-memory request observations; no private records or phase labels are exported.
    prompt = investigation_prompt(start_ns, end_ns, records)
    (destination / "prompt.md").write_text(prompt)
    incident = {"symptom": prompt.split("\n\n")[1],
                "start_utc": datetime.datetime.fromtimestamp(start_ns / 1e9, datetime.timezone.utc).isoformat(),
                "end_utc": datetime.datetime.fromtimestamp(end_ns / 1e9, datetime.timezone.utc).isoformat()}
    (destination / "incident.json").write_text(json.dumps(incident, indent=2) + "\n")
    return destination
