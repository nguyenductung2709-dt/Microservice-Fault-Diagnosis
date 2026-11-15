"""Read-only backend exports used for experiment validation and agent evidence."""

import concurrent.futures
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter

from faults import write_json


def api(base, path, parameters=None, headers=None):
    if parameters:
        path += "?" + urllib.parse.urlencode(parameters)
    request = urllib.request.Request(base + path, headers=headers or {})
    with urllib.request.urlopen(request, timeout=20) as response:
        return json.load(response)


def log_key(entry):
    return (int(entry["timestamp_unix_ns"]), json.dumps(entry["labels"], sort_keys=True),
            entry["line"], json.dumps(entry["metadata"], sort_keys=True))


def collect_logs(fetch, start_ns, end_ns, limit=2000):
    """Overlap the boundary timestamp; preserve repeated identical log lines.

    Pages stay well under Loki's 4 MB internal gRPC message limit: larger pages
    are computed but never delivered, and the request times out.
    """
    cursor, boundary, entries = start_ns, Counter(), []
    while cursor <= end_ns:
        payload = fetch(cursor, end_ns, limit)
        if payload.get("status") != "success":
            raise RuntimeError("Loki query failed: " + str(payload))
        page = []
        for stream in payload["data"]["result"]:
            for value in stream["values"]:
                page.append({"timestamp_unix_ns": value[0], "labels": stream["stream"],
                             "line": value[1], "metadata": value[2] if len(value) > 2 else {}})
        page.sort(key=log_key)
        skip = boundary.copy()
        for entry in page:
            key = log_key(entry)
            if skip[key]:
                skip[key] -= 1
            else:
                entries.append(entry)
        if len(page) < limit:
            return entries
        last = int(page[-1]["timestamp_unix_ns"])
        if last == cursor:
            raise RuntimeError("Loki page is full at a single timestamp; export completeness cannot be guaranteed")
        cursor = last
        boundary = Counter(log_key(entry) for entry in page if int(entry["timestamp_unix_ns"]) == cursor)
    return entries


def export(endpoints, project, start_ns, end_ns, requests, output, settle_seconds=10):
    time.sleep(settle_seconds)
    metrics_query = '{job="hotel-reservation"}'
    metrics = api(endpoints["prometheus"], "/api/v1/query_range", {
        "query": metrics_query, "start": start_ns / 1e9, "end": end_ns / 1e9, "step": 10,
    })
    if metrics.get("status") != "success":
        raise RuntimeError("Prometheus range query failed")
    write_json(output / "metrics.json.gz", {"query": metrics_query, "step_seconds": 10, "response": metrics})
    selector = '{job="hotel-reservation",compose_project="' + project + '"}'

    def fetch_logs(start, end, limit):
        return api(endpoints["loki"], "/loki/api/v1/query_range", {
            "query": selector, "start": str(start), "end": str(end), "limit": limit, "direction": "forward",
        }, {"X-Loki-Response-Encoding-Flags": "categorize-labels"})

    logs = collect_logs(fetch_logs, start_ns, end_ns)
    write_json(output / "logs.json.gz", {"query": selector, "entries": logs, "complete": True})
    trace_ids = {request["trace_id"] for request in requests if request.get("trace_id") and request["started_unix_ns"] >= start_ns}
    traces, missing = {}, set(trace_ids)

    def fetch_trace(trace_id):
        try:
            payload = api(endpoints["jaeger"], "/api/traces/" + trace_id)
            return trace_id, (payload.get("data") or [None])[0]
        except urllib.error.HTTPError as error:
            if error.code == 404:
                return trace_id, None
            raise

    deadline = time.monotonic() + 20
    while missing:
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            for trace_id, trace in pool.map(fetch_trace, sorted(missing)):
                if trace:
                    traces[trace_id] = trace
        missing.difference_update(traces)
        if not missing or time.monotonic() >= deadline:
            break
        time.sleep(2)
    write_json(output / "traces.json.gz", {"data": list(traces.values()), "missing_trace_ids": sorted(missing)})
    return metrics["data"]["result"], logs, list(traces.values()), sorted(missing)


SERVICES = ("frontend", "search", "geo", "profile", "rate", "reservation", "review", "user",
            "recommendation", "attractions")
