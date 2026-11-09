"""Incident context supplied to the agent, without telemetry or fault labels."""

from dataclasses import dataclass
import datetime
import hashlib
import json
from pathlib import Path


def unix_ns(value):
    stamp = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
    if stamp.tzinfo is None:
        raise ValueError("Use an ISO 8601 timestamp with a timezone")
    epoch = datetime.datetime(1970, 1, 1, tzinfo=datetime.timezone.utc)
    delta = stamp.astimezone(datetime.timezone.utc) - epoch
    return ((delta.days * 86400 + delta.seconds) * 1000000 + delta.microseconds) * 1000


def utc(ns):
    return datetime.datetime.fromtimestamp(ns / 1e9, datetime.timezone.utc).isoformat()


@dataclass(frozen=True)
class Incident:
    symptom: str
    start_utc: str
    end_utc: str

    def __post_init__(self):
        if not isinstance(self.symptom, str) or not self.symptom.strip():
            raise ValueError("An incident symptom is required")
        if not 0 < unix_ns(self.end_utc) - unix_ns(self.start_utc) <= 86400 * 10**9:
            raise ValueError("Use an observation window greater than zero and at most 24 hours")

    @classmethod
    def load(cls, path):
        path = Path(path)
        if path.is_dir():
            path = (path / "agent_input" if (path / "agent_input").is_dir() else path) / "incident.json"
        if path.is_symlink() or not path.is_file():
            raise ValueError(f"Missing regular incident context: {path}")
        data = json.loads(path.read_text())
        return cls(**{key: data[key] for key in ("symptom", "start_utc", "end_utc")})

    @property
    def prompt(self):
        return (f"Reported symptom: {self.symptom}\nObservation window: {self.start_utc} through {self.end_utc}.\n"
                "Determine whether an incident is supported and investigate its cause using the monitoring tools.")

    @property
    def fingerprint(self):
        return hashlib.sha256(self.prompt.encode()).hexdigest()
