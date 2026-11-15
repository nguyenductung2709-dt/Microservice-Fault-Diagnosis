"""Read-only HTTP tools for Prometheus, Loki, and the pinned Jaeger 1.76 API."""

from dataclasses import dataclass
import json
import math
import re
import urllib.error
import urllib.parse
import urllib.request

from incident import unix_ns, utc
from measurements import Measurements


TIMES = {"start_utc": {"type": "string", "description": "ISO 8601 timestamp with timezone, inclusive."},
         "end_utc": {"type": "string", "description": "ISO 8601 timestamp with timezone; stay within the observation window."}}
STEP = {"type": "number", "minimum": 1, "description": "Evaluation step in seconds; use 10 initially."}
LIMIT = {"type": "integer", "minimum": 1, "maximum": 50, "description": "Maximum returned entries/series/traces; start with 10."}


def tool(name, description, properties):
    return {"name": name, "description": description,
            "parameters": {"type": "object", "properties": properties,
                           "required": list(properties), "additionalProperties": False}}


TOOLS = [
    tool("query_metrics", "Evaluate native PromQL against Prometheus. Empty query discovers metric names. "
         "Counters need rate/increase; duration sums alone do not establish latency. Responses mark partial results.",
         {"query": {"type": "string"}, **TIMES, "step_seconds": STEP, "limit": LIMIT}),
    tool("query_logs", "Evaluate native LogQL against Loki: raw logs or numeric aggregations. Empty query discovers labels/services. "
         "Use {service_name=\"...\"} | json to inspect fields. Parsed dotted keys use underscores. "
         "Use LogQL aggregations for population counts and means; limited log samples cannot establish totals.",
         {"query": {"type": "string"}, **TIMES, "step_seconds": STEP, "limit": LIMIT,
          "direction": {"type": "string", "enum": ["forward", "backward"]}}),
    tool("find_traces", "Search Jaeger for representative traces by service, operation and minimum span duration. "
         "Empty service discovers service names; empty operation matches all operations. "
         "Results are a limited sample, not population statistics or globally slowest traces.",
         {"service": {"type": "string"}, "operation": {"type": "string"}, **TIMES,
          "min_duration_ms": {"type": "number", "minimum": 0}, "limit": LIMIT}),
    tool("get_trace", "Retrieve a trace from Jaeger with service names, parent references, durations, tags and events. "
         "Follow next_offset for remaining spans. Only traces overlapping the observation window are returned.",
         {"trace_id": {"type": "string"}, "offset": {"type": "integer", "minimum": 0},
          "limit": {"type": "integer", "minimum": 1, "maximum": 100}}),
]


FILTERS = {"type": "array", "maxItems": 12, "items": {"type": "object", "properties": {
    "field": {"type": "string"}, "value": {"type": "string"}}, "required": ["field", "value"], "additionalProperties": False},
    "description": "Equality filters. For logs use parsed field names from schema discovery; for metrics use exact observed label names. [] means no extra filters."}
WINDOWS = {"type": "array", "maxItems": 6, "items": {"type": "object", "properties": {
    "label": {"type": "string"}, **TIMES}, "required": ["label", "start_utc", "end_utc"], "additionalProperties": False},
    "description": "[] summarizes the whole observation window. Or choose 1-6 windows each >= 1 second. Boundaries are rounded inward to backend millisecond precision."}
TOOLS += [
    tool("summarize_timeseries", "Summarize a selected metric in consecutive, nonoverlapping time buckets to inspect when behavior changes. "
         "Optionally group by discovered labels to compare populations and their composition. Start with 4-6 buckets; counters need at least two scrapes per bucket. "
         "counter_increase/rate apply to counters, duration_mean to histogram base names (weighted sum/count), gauge_mean to gauges. "
         "Missing values stay null. Returns named windows for numerical claim comparisons; compare windows in the SAME group. "
         "This tool returns measurements, not baseline/fault boundaries or a cause.", {
        "metric": {"type": "string"}, "filters": FILTERS,
        "statistic": {"type": "string", "enum": ["counter_increase", "counter_rate", "duration_mean", "gauge_mean"]},
        "group_by": {"type": "array", "maxItems": 2, "items": {"type": "string"},
                     "description": "Zero to two observed label names. [] combines all matching series."},
        **TIMES, "buckets": {"type": "integer", "minimum": 2, "maximum": 24},
        "group_limit": {"type": "integer", "minimum": 1, "maximum": 12}}),
    tool("compare_log_distribution", "Compare mean, p95, p99, event counts and fraction above a fixed threshold in matching log populations across windows. "
         "Prefer this for route-level latency and tail-frequency comparisons over native LogQL. Drops per-event labels to avoid series-limit errors. "
         "Use group_by (a categorical request field from schema discovery, such as a route or endpoint) to compare event counts, traffic shares and within-group latency over identical windows; empty group_by combines populations. Grouped results label windows <group>.<window> (for example g1.b2 and all.b2); cite those exact labels in claim comparisons. Use discovered fields and comparable reference/affected windows. "
         "Start with windows=[] for six consecutive buckets, then narrow intervals if needed. A threshold is a measurement choice, not automatically a breached SLO.", {
        "service":{"type":"string"}, "event":{"type":"string"}, "filters":FILTERS,
        "measure":{"type":"string"}, "threshold":{"type":"number","minimum":0},
        "windows":{**WINDOWS,"description":"[] creates six consecutive buckets across the observation window (fewer for windows shorter than six seconds). Use [] for initial triage; explicit windows allow focused follow-up comparisons."},
        "group_by":{"type":"string","description":"Observed categorical field from schema discovery, such as a route or endpoint field; empty combines all matching events."}}),
    tool("compare_dependency", "Compare a chosen dependency operation when relevant to the current hypothesis. Measures duration per operation AND operations per incoming parent RPC across the SAME time windows using population metrics. "
         "Use scope_id returned by discover_schema(backend=dependencies); all service, dependency and parent RPC labels are resolved automatically. "
         "[] windows summarizes the whole observation window; choose explicit intervals to compare changes. The tool returns measurements, not a root-cause label.", {
        "scope_id": {"type": "string"}, "windows": WINDOWS}),
    tool("compare_trace_paths", "Compare request-path structure across windows from traces sampled evenly within each window. "
         "For each (service, operation) span kind on those traces returns calls_per_trace, mean_ms, p95_ms and self_ms (time not covered by "
         "the span's own child spans, i.e. inside that component including local waiting). Separates more calls from slower calls, and time "
         "inside a component from time waiting on its dependencies. Pass the entry service of the affected requests; operation optional. "
         "[] windows gives four consecutive buckets; or choose up to four reference/affected windows. Returns sampled estimates, not a cause.", {
        "service": {"type": "string"}, "operation": {"type": "string", "description": "Exact trace operation name, or empty for all."},
        "windows": {**WINDOWS, "maxItems": 4}, "traces_per_window": {"type": "integer", "minimum": 20, "maximum": 200,
                                                                    "description": "Sampled traces per window; 120 is a good default."}}),
    tool("discover_schema", "Discover exact metric labels/values, indexed log labels versus parsed JSON fields and event examples, "
         "exact trace operation names, or dependency-operation/parent-RPC combinations (backend=dependencies). Use before guessing filters or operations. Empty metric/service discovers names.", {
        "backend": {"type": "string", "enum": ["metrics", "logs", "traces", "dependencies"]},
        "service": {"type": "string"}, "metric": {"type": "string"}, **TIMES}),
    tool("aggregate_logs", "Reliable population count, numeric sum or weighted mean over chosen windows in Loki. "
         "Prefer this over writing LogQL for comparisons. Choose explicit windows to compare changes; [] summarizes the whole observation window. "
         "Choose event/measure/filters from schema discovery. Parsed request fields go in filters, not stream selectors. "
         "mean of a count field measures work per event; mean duration_ms measures event latency. Units are those of the selected field.", {
        "service": {"type": "string"}, "event": {"type": "string", "description": "Exact event name or empty for all events."},
        "filters": FILTERS, "measure": {"type": "string", "description": "Numeric parsed field for sum/mean; empty for count."},
        "statistic": {"type": "string", "enum": ["count", "sum", "mean"]}, "windows": WINDOWS}),
    tool("aggregate_metrics", "Reliable counter increase, counter rate, or duration mean comparisons in Prometheus. "
         "duration_mean takes a histogram BASE name and computes sum increase / count increase in the metric's native duration units. "
         "Use discovered labels and sufficiently long windows for at least two scrapes. [] windows summarizes the whole observation window.", {
        "metric": {"type": "string"}, "filters": FILTERS,
        "statistic": {"type": "string", "enum": ["counter_increase", "counter_rate", "duration_mean"]}, "windows": WINDOWS}),
]


@dataclass
class QueryResult:
    data: dict
    sources: list


class BackendError(ValueError):
    def __init__(self, message, source):
        super().__init__(message)
        self.source = source


class Monitoring(Measurements):
    def __init__(self, incident, prometheus="http://127.0.0.1:9090", loki="http://127.0.0.1:3100",
                 jaeger="http://127.0.0.1:16686", max_chars=12000):
        self.incident = incident
        self.urls = {"prometheus": prometheus.rstrip("/"), "loki": loki.rstrip("/"), "jaeger": jaeger.rstrip("/")}
        for url in self.urls.values():
            parts = urllib.parse.urlsplit(url)
            if parts.scheme not in ("http", "https") or not parts.netloc or parts.query or parts.fragment or parts.username is not None:
                raise ValueError("Monitoring endpoints must be HTTP(S) base URLs without credentials or query strings")
        if max_chars < 1000:
            raise ValueError("Use a result budget of at least 1000 characters")
        self.max_chars = max_chars

    def _window(self, start, end, step=None):
        lower, upper = unix_ns(start), unix_ns(end)
        if not unix_ns(self.incident.start_utc) <= lower < upper <= unix_ns(self.incident.end_utc):
            raise ValueError("Query times must be inside the supplied observation window")
        if step is not None and (not isinstance(step, (int, float)) or isinstance(step, bool)
                                 or not math.isfinite(step) or step < 1 or (upper - lower) / 1e9 / step > 360):
            raise ValueError("Use step >= 1 second with at most 360 evaluation intervals; increase step or narrow the window")
        return lower, upper

    @staticmethod
    def _limit(limit, maximum=50):
        if type(limit) is not int or not 1 <= limit <= maximum:
            raise ValueError(f"Use a limit from 1 to {maximum}")

    def _fetch(self, backend, path, parameters=None):
        source = {"backend": backend, "path": path, "parameters": parameters or {}}
        url = self.urls[backend] + path
        if parameters:
            url += "?" + urllib.parse.urlencode(parameters)
        try:
            request = urllib.request.Request(url, headers={"Accept": "application/json"}, method="GET")
            with urllib.request.urlopen(request, timeout=20) as response:
                body = response.read(8 * 1024 * 1024 + 1)
            if len(body) > 8 * 1024 * 1024:
                raise ValueError("Backend response exceeds 8 MiB; narrow the query")
            payload = json.loads(body)
            source["response"] = payload
            if not isinstance(payload, dict):
                raise ValueError("Expected a JSON object from the monitoring backend")
            if payload.get("status") == "error" or payload.get("errors"):
                raise ValueError(str(payload.get("error") or payload.get("errors") or "Unspecified backend error"))
        except urllib.error.HTTPError as error:
            detail = error.read(4000).decode(errors="replace")
            source.update(http_status=error.code, error=detail)
            raise BackendError(f"{backend} HTTP {error.code}: {detail}", source) from error
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as error:
            source["error"] = str(error)
            raise BackendError(f"{backend}: {error}", source) from error
        return payload, source

    def _take(self, rows, limit, source):
        page = []
        for row in rows[:limit]:
            if len(json.dumps(page + [row], ensure_ascii=False)) > self.max_chars:
                if not page:
                    raise BackendError("One result exceeds the response budget; select fewer fields or use an aggregation", source)
                break
            page.append(row)
        return page, len(rows) > len(page)

    def _series(self, payload, source, limit, lower, upper):
        data = payload["data"]
        rows, excluded = [], 0
        for row in data["result"]:
            samples = []
            for stamp, value in row.get("values", []):
                timestamp = int(float(stamp) * 1e9)
                if lower <= timestamp <= upper:
                    samples.append([utc(timestamp), value])
                else:
                    excluded += 1
            rows.append({"labels": row.get("metric", {}), "samples": samples,
                         **({"value": row["value"]} if "value" in row else {}),
                         **({"histograms": row["histograms"]} if "histograms" in row else {})})
        page, partial = self._take(rows, limit, source)
        return QueryResult({"result_type": data["resultType"], "series": page,
                            "comparison_fields": {"value": {"units": "native query units", "quantity": "one unambiguous numerical series"}},
                            "partial": partial, "returned_series": len(page),
                            "alignment_samples_excluded": excluded, "warnings": payload.get("warnings", []),
                            "note": "Evaluation timestamps are UTC. Backend-aligned samples outside the requested range are excluded. "
                                    "Range functions can use history before each evaluation time."}, [source])

    def query_metrics(self, query, start_utc, end_utc, step_seconds=10, limit=10):
        lower, upper = self._window(start_utc, end_utc, step_seconds)
        self._limit(limit)
        if not isinstance(query, str) or len(query) > 4000:
            raise ValueError("Use a PromQL query of at most 4000 characters")
        if not query.strip():
            raw, source = self._fetch("prometheus", "/api/v1/label/__name__/values", {"start": start_utc, "end": end_utc})
            names, partial = self._take(raw["data"], 500, source)
            return QueryResult({"metric_names": names, "partial": partial}, [source])
        raw, source = self._fetch("prometheus", "/api/v1/query_range", {
            "query": query, "start": start_utc, "end": end_utc, "step": step_seconds, "limit": limit + 1, "timeout": "15s"})
        return self._series(raw, source, limit, lower, upper)

    def query_logs(self, query, start_utc, end_utc, step_seconds=10, limit=10, direction="forward"):
        lower, upper = self._window(start_utc, end_utc, step_seconds)
        self._limit(limit)
        if direction not in ("forward", "backward") or not isinstance(query, str) or len(query) > 4000:
            raise ValueError("Use native LogQL, a valid direction, and at most 4000 query characters")
        if not query.strip():
            parameters = {"start": str(lower), "end": str(upper)}
            labels, first = self._fetch("loki", "/loki/api/v1/labels", parameters)
            services, second = self._fetch("loki", "/loki/api/v1/label/service_name/values", parameters)
            return QueryResult({"label_names": labels["data"], "service_names": services["data"]}, [first, second])
        raw, source = self._fetch("loki", "/loki/api/v1/query_range", {
            "query": query, "start": str(lower), "end": str(upper), "step": step_seconds,
            "limit": limit + 1, "direction": direction})
        if raw["data"]["resultType"] != "streams":
            return self._series(raw, source, limit, lower, upper)
        rows = []
        for stream in raw["data"]["result"]:
            for stamp, line, *_ in stream["values"]:
                try:
                    fields = json.loads(line)
                except ValueError:
                    fields = None
                rows.append({"timestamp_unix_ns": stamp, "time_utc": utc(int(stamp)),
                             "labels": {key: value for key, value in stream["stream"].items()
                                        if key in getattr(self, "_indexed_log_labels", stream["stream"])},
                             **({"fields": fields} if isinstance(fields, dict) else {"line": line})})
        rows.sort(key=lambda row: int(row["timestamp_unix_ns"]), reverse=direction == "backward")
        page, partial = self._take(rows, limit, source)
        return QueryResult({"result_type": "streams", "entries": page, "partial": partial,
                            "returned_entries": len(page), "warnings": raw.get("warnings", []),
                            "note": "Partial results are samples, not population counts. Use LogQL aggregations or refine the time range."}, [source])

    @staticmethod
    def _span(trace, span):
        tags = {item["key"]: item.get("value") for item in span.get("tags", [])}
        error = (tags.get("error") is True or bool(tags.get("error.type"))
                 or str(tags.get("otel.status_code", "")).upper() == "ERROR"
                 or str(tags.get("rpc.grpc.status_code", "0")) not in ("0", "", "None")
                 or str(tags.get("http.response.status_code", "")).startswith("5"))
        return {"span_id": span["spanID"], "service": trace["processes"].get(span["processID"], {}).get("serviceName", "unknown"),
                "operation": span["operationName"], "start_utc": utc(span["startTime"] * 1000),
                "duration_ms": span["duration"] / 1000, "error": error,
                "parents": span.get("references", []), "tags": {key: value for key, value in tags.items()
                    if key.startswith(("error", "dependency.", "db.")) or key in ("http.route", "http.response.status_code", "rpc.grpc.status_code", "fallback", "otel.status_code")},
                "events": span.get("logs", []), "warnings": span.get("warnings", [])}

    def find_traces(self, service, operation, start_utc, end_utc, min_duration_ms=0, limit=5):
        lower, upper = self._window(start_utc, end_utc)
        self._limit(limit)
        if (not isinstance(service, str) or not isinstance(operation, str)
                or not isinstance(min_duration_ms, (int, float)) or not math.isfinite(min_duration_ms) or min_duration_ms < 0):
            raise ValueError("Provide a service, operation, and finite nonnegative minimum duration")
        if not service:
            raw, source = self._fetch("jaeger", "/api/services")
            return QueryResult({"service_names": raw["data"]}, [source])
        parameters = {"service": service, "start": str(lower // 1000), "end": str(upper // 1000), "limit": limit + 1}
        if operation:
            parameters["operation"] = operation
        if min_duration_ms:
            parameters["minDuration"] = f"{min_duration_ms}ms"
        raw, source = self._fetch("jaeger", "/api/traces", parameters)
        rows = []
        for trace in raw["data"]:
            spans = [self._span(trace, span) for span in trace["spans"]]
            matches = [span for span in spans if span["service"] == service and (not operation or span["operation"] == operation)
                       and lower <= unix_ns(span["start_utc"]) < upper and span["duration_ms"] >= min_duration_ms]
            if matches:
                rows.append({"trace_id": trace["traceID"], "start_utc": min(span["start_utc"] for span in spans),
                             "max_matching_duration_ms": max(span["duration_ms"] for span in matches),
                             "matching_operations": sorted({span["operation"] for span in matches}),
                             "services": sorted({span["service"] for span in spans}),
                             "error_span_count": sum(span["error"] for span in spans), "span_count": len(spans)})
        rows.sort(key=lambda row: row["max_matching_duration_ms"], reverse=True)
        page, partial = self._take(rows, limit, source)
        sources, available_operations = [source], None
        if not page and operation:
            catalog, catalog_source = self._fetch('jaeger', '/api/operations', {'service': service})
            sources.append(catalog_source)
            names = [row['name'] if isinstance(row, dict) else row for row in catalog['data']]
            available_operations, _ = self._take(sorted(set(names)), 100, catalog_source)
        return QueryResult({"traces": page, "partial": partial or len(raw["data"]) >= limit + 1,
                            "available_operations_if_empty": available_operations,
                            "sample_start_range": {"earliest": min(row['start_utc'] for row in page),
                                                   "latest": max(row['start_utc'] for row in page)} if page else None,
                            "note": "Limited Jaeger search sample, sorted within the sample. Not global percentiles or globally slowest traces. "
                                    "Search results may cover only the recent end of the requested interval. Narrow times to the observed regression/reference "
                                    "and adjust the duration filter to the behavior being explained. If empty, use the exact operation names returned in available_operations_if_empty; "
                                    "the catalog itself is not restricted to the requested interval."}, sources)

    def get_trace(self, trace_id, offset=0, limit=40):
        if not isinstance(trace_id, str) or not re.fullmatch(r"[0-9a-fA-F]{1,32}", trace_id):
            raise ValueError("Provide a hexadecimal Jaeger trace ID")
        self._limit(limit, 100)
        if type(offset) is not int or offset < 0:
            raise ValueError("Use a nonnegative span offset")
        raw, source = self._fetch("jaeger", "/api/traces/" + trace_id)
        if not raw["data"] or not raw["data"][0]["spans"]:
            return QueryResult({"trace_id": trace_id, "spans": [], "note": "No trace data returned; this is not proof of health."}, [source])
        trace = raw["data"][0]
        lower = min(span["startTime"] * 1000 for span in trace["spans"])
        upper = max((span["startTime"] + span["duration"]) * 1000 for span in trace["spans"])
        if upper < unix_ns(self.incident.start_utc) or lower > unix_ns(self.incident.end_utc):
            raise BackendError("Trace does not overlap the observation window", source)
        spans = sorted((self._span(trace, span) for span in trace["spans"]), key=lambda span: (span["start_utc"], span["span_id"]))
        page, partial = self._take(spans[offset:], limit, source)
        following = offset + len(page)
        return QueryResult({"trace_id": trace["traceID"], "spans": page, "span_count": len(spans),
                            "partial": partial, "next_offset": following if partial else None,
                            "warnings": trace.get("warnings", [])}, [source])

    def check(self):
        start, end = self.incident.start_utc, self.incident.end_utc
        metrics = self.query_metrics("", start, end).data
        logs = self.query_logs("", start, end).data
        traces = self.find_traces("", "", start, end).data
        return {"observation_start": start, "observation_end": end,
                "metric_names": metrics["metric_names"], "log_services": logs["service_names"],
                "trace_services": traces["service_names"]}
