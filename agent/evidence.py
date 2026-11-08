"""Read-only access to one exported evidence bundle; control files are excluded."""

import gzip
import hashlib
import json
from pathlib import Path

from observations import metric_analysis, recorded_error, utc_time

FILES = ("metrics.json", "logs.json", "traces.json")

READ_TOOL = {
    "type": "function", "name": "read_evidence",
    "description": "Search original records with AND terms. field:value matches exact fields; plain terms search JSON. "
                   "offset counts matches. Follow next_offset to page. One oversized record stays whole.",
    "parameters": {"type": "object", "additionalProperties": False,
        "properties": {"file": {"type": "string", "enum": list(FILES)},
                       "contains": {"type": "array", "items": {"type": "string"}},
                       "offset": {"type": "integer", "minimum": 0},
                       "limit": {"type": "integer", "minimum": 1, "maximum": 20}},
        "required": ["file", "contains", "offset", "limit"]},
}

TRACE_TOOL = {
    "type": "function", "name": "read_trace",
    "description": "Follow a trace ID. Returns a compact parent graph and paged original spans. "
                   "Inspect originals before citing indices; missing spans limit conclusions.",
    "parameters": {"type": "object", "additionalProperties": False,
        "properties": {"trace_id": {"type": "string"}, "offset": {"type": "integer", "minimum": 0},
                       "limit": {"type": "integer", "minimum": 1, "maximum": 20}},
        "required": ["trace_id", "offset", "limit"]},
}

def log_fields(row):
    try:
        value = json.loads(row.get("line", "{}"))
        return value if isinstance(value, dict) else {}
    except (ValueError, TypeError):
        return {}


class Evidence:
    def __init__(self, directory, page_chars=6000):
        directory = Path(directory).resolve(strict=True)
        self.hashes = {}
        def load(name, raw=False):
            path = directory / name
            if not path.exists() and name.endswith(".json"):
                path = directory / (name + ".gz")
            if path.is_symlink() or not path.is_file():
                raise ValueError(f"Missing regular evidence file: {path}")
            self.hashes[name] = hashlib.sha256(path.read_bytes()).hexdigest()
            opener = gzip.open if path.suffix == ".gz" else open
            with opener(path, "rt", encoding="utf-8") as handle:
                return handle.read() if raw else json.load(handle)
        self.prompt = load("prompt.md", raw=True)
        if not self.prompt.strip():
            raise ValueError("Incident prompt is empty")
        metrics, logs, traces = (load(name) for name in FILES)
        if metrics["response"]["status"] != "success":
            raise ValueError("Metrics export did not succeed")
        self.rows = {"metrics.json": metrics["response"]["data"]["result"],
                     "logs.json": logs["entries"], "traces.json": []}
        for trace in traces["data"]:
            for span in trace["spans"]:
                self.rows["traces.json"].append({**span, "traceID": trace["traceID"], "service_name":
                    trace["processes"].get(span["processID"], {}).get("serviceName", "unknown")})
        self.page_chars = page_chars
        self.searchable = {name: [json.dumps(row, ensure_ascii=False).casefold() for row in rows]
                           for name, rows in self.rows.items()}
        self.inventory = {
            "record_counts": {name: len(rows) for name, rows in self.rows.items()},
            "metric_names": sorted({row["metric"]["__name__"] for row in self.rows["metrics.json"]}),
            "services": sorted({row["service_name"] for row in self.rows["traces.json"]}),
            "log_events": sorted({str(log_fields(row)["event"]) for row in self.rows["logs.json"] if log_fields(row).get("event")}),
            "span_operations": sorted({row["operationName"] for row in self.rows["traces.json"]}),
            "logs_complete": logs.get("complete"), "missing_trace_ids": traces.get("missing_trace_ids", []),
        }

    def read(self, file, contains, offset, limit):
        if file not in FILES or not isinstance(contains, list) or not all(isinstance(term, str) for term in contains):
            raise ValueError("Choose an evidence file and a list of AND search terms")
        matches = [i for i, text in enumerate(self.searchable[file])
                   if all(self._matches(file, i, text, term.casefold()) for term in contains)]
        return self._page(file, matches, offset, limit)

    def _matches(self, file, index, text, term):
        if ":" not in term:
            return term in text
        key, value = term.split(":", 1)
        row = self.rows[file][index]
        if file == "metrics.json":
            fields = row["metric"]
        elif file == "logs.json":
            fields = {**row.get("labels", {}), **log_fields(row)}
        else:
            fields = {**row, **{tag["key"]: tag.get("value") for tag in row.get("tags", [])}}
        fields = {name.casefold(): item for name, item in fields.items()}
        aliases = {"service": ("service_name", "service.name"), "dependency": ("dependency.name",),
                   "trace_id": ("trace_id", "traceid")}
        keys = aliases.get(key, (key,))
        if key in aliases or any(name in fields for name in keys):
            return any(str(fields.get(name, "")).casefold() == value for name in keys)
        return term in text

    def _page(self, file, matches, offset, limit):
        if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 20:
            raise ValueError("Use offset >= 0 and a limit between 1 and 20")
        records, size = [], 0
        for index in matches[offset:offset + limit]:
            row = self.rows[file][index]
            item = {"index": index, "record": row}
            if file == "logs.json":
                item.update(decoded_line=log_fields(row), timestamp_utc=utc_time(row.get("timestamp_unix_ns"), 1e9))
            elif file == "metrics.json":
                item["analysis"] = metric_analysis(row, self.rows[file])
            length = len(json.dumps(item, ensure_ascii=False))
            if records and size + length > self.page_chars:
                break
            records.append(item)
            size += length
        following = offset + len(records)
        return {"file": file, "total_matches": len(matches), "records": records,
                "next_offset": following if following < len(matches) else None}

    def read_trace(self, trace_id, offset, limit):
        if not isinstance(trace_id, str) or not trace_id:
            raise ValueError("Provide a trace ID")
        indices = [i for i, row in enumerate(self.rows["traces.json"]) if row["traceID"] == trace_id]
        graph = []
        for index in indices:
            row = self.rows["traces.json"][index]
            tags = {tag["key"]: tag.get("value") for tag in row.get("tags", [])}
            graph.append({"index": index, "span_id": row["spanID"], "service": row["service_name"],
                          "operation": row["operationName"], "duration_ms": row["duration"] / 1000,
                          "start_utc": utc_time(row["startTime"], 1e6), "error": recorded_error(tags),
                          "dependency": tags.get("dependency.name"), "parents": row.get("references", [])})
        page = self._page("traces.json", indices, offset, limit)
        return {**page, "graph": graph, "note": "Graph fields are projections. Inspect original records before citing their indices."}
