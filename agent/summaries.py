"""Time-window aggregation over evidence, without experiment-phase labels."""

import datetime
import json
import math


SUMMARY_TOOL = {
    "type": "function", "name": "summarize_evidence", "strict": True,
    "description": "Compare a service's logs or spans in time buckets. Returns durations, cache counts, and original record pointers. "
                   "Select your own time windows. Read original records before citing; this query does not inspect them.",
    "parameters": {
        "type": "object", "additionalProperties": False,
        "properties": {
            "file": {"type": "string", "enum": ["logs.json", "traces.json"]},
            "service": {"type": "string"},
            "operation": {"type": "string", "description": "Exact log event or span operation; empty string includes all."},
            "start_utc": {"type": "string", "description": "ISO 8601 with timezone, inclusive."},
            "end_utc": {"type": "string", "description": "ISO 8601 with timezone, exclusive."},
            "buckets": {"type": "integer", "minimum": 1, "maximum": 12},
        },
        "required": ["file", "service", "operation", "start_utc", "end_utc", "buckets"],
    },
}


def summarize(rows, file, service, operation, start_utc, end_utc, buckets):
    if file not in ("logs.json", "traces.json"):
        raise ValueError("Choose logs.json or traces.json")
    if not isinstance(service, str) or not service or not isinstance(operation, str):
        raise ValueError("Provide a service and operation string")
    if type(buckets) is not int or not 1 <= buckets <= 12:
        raise ValueError("Use between 1 and 12 buckets")
    times = [datetime.datetime.fromisoformat(value.replace("Z", "+00:00")) for value in (start_utc, end_utc)]
    if any(value.tzinfo is None for value in times) or times[0] >= times[1]:
        raise ValueError("Use timezone-aware timestamps with start before end")
    lower, upper = [value.timestamp() for value in times]
    groups = [[] for _ in range(buckets)]
    for index, row in enumerate(rows[file]):
        fields = {}
        if file == "logs.json":
            try:
                fields = json.loads(row.get("line", "{}"))
            except (ValueError, TypeError):
                continue
            if not isinstance(fields, dict):
                continue
            identity = fields.get("service.name", row.get("labels", {}).get("service_name"))
            name, stamp, duration = fields.get("event"), int(row["timestamp_unix_ns"]) / 1e9, fields.get("duration_ms")
        else:
            identity, name, stamp = row.get("service_name"), row.get("operationName"), row["startTime"] / 1e6
            duration = row.get("duration", 0) / 1000
        if identity != service or (operation and name != operation) or not lower <= stamp < upper:
            continue
        bucket = min(buckets - 1, int((stamp - lower) / (upper - lower) * buckets))
        groups[bucket].append((index, duration, fields))
    result = []
    for bucket, records in enumerate(groups):
        timed = [(index, value) for index, value, _ in records
                 if isinstance(value, (int, float)) and math.isfinite(value)]
        durations = sorted(value for _, value in timed)
        counts = {key: sum(fields.get(key, 0) for _, _, fields in records)
                  for key in ("requested_hotel_count", "cache_hit_hotel_count", "cache_miss_hotel_count")}
        pointers = {"first": records[0][0], "last": records[-1][0]} if records else {}
        if timed:
            pointers["slowest"] = max(timed, key=lambda item: item[1])[0]
        if counts["requested_hotel_count"]:
            pointers["most_cache_misses"] = max(records, key=lambda item: item[2].get("cache_miss_hotel_count", 0))[0]
        boundaries = [datetime.datetime.fromtimestamp(lower + (upper - lower) * b / buckets,
                                                      datetime.timezone.utc).isoformat()
                      for b in (bucket, bucket + 1)]
        result.append({"start_utc": boundaries[0], "end_utc": boundaries[1], "count": len(records),
                       "duration_count": len(durations),
                       "mean_ms": sum(durations) / len(durations) if durations else None,
                       "p95_ms": durations[math.ceil(.95 * len(durations)) - 1] if durations else None,
                       "p99_ms": durations[math.ceil(.99 * len(durations)) - 1] if durations else None,
                       **counts, "cache_miss_fraction": counts["cache_miss_hotel_count"] / counts["requested_hotel_count"]
                       if counts["requested_hotel_count"] else None, "original_indices": pointers})
    return {"file": file, "service": service, "operation": operation, "buckets": result,
            "note": "Only exported records are counted. Span counts are operations, not logical requests. "
                    "Use read_evidence to inspect original_indices before citing. These aggregates are observations, not causes."}
