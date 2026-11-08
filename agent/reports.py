"""Structured hypotheses and source-rendered observations for local diagnoses."""

import json

from observations import metric_analysis, recorded_error, utc_time


REPORT_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "properties": {
        "incident": {"type": "string", "enum": ["yes", "no", "inconclusive"]},
        "component": {"type": ["string", "null"]},
        "mechanism": {"type": "string", "enum": ["connectivity_failure", "unresponsive_dependency",
                                                  "resource_contention", "application_error", "unknown"]},
        "confidence": {"type": "string", "enum": ["low", "medium", "high"]},
        "evidence": {"type": "array", "maxItems": 12, "items": {
            "type": "object", "additionalProperties": False,
            "properties": {"file": {"type": "string", "enum": ["metrics.json", "logs.json", "traces.json"]},
                           "index": {"type": "integer", "minimum": 0}},
            "required": ["file", "index"],
        }},
        "uncertainty": {"type": "string", "maxLength": 600},
    },
    "required": ["incident", "component", "mechanism", "confidence", "evidence", "uncertainty"],
}

REPORT_INSTRUCTIONS = """Your final response MUST be a JSON object with these keys:
incident (yes/no/inconclusive), component (failing service/dependency/resource name,
or null if unresolved), mechanism (connectivity_failure/unresponsive_dependency/
resource_contention/application_error/unknown), confidence (low/medium/high),
evidence (list of {file,index} for inspected original records), and uncertainty
(a short statement of what remains unproven). Choose the cause from observations,
not from service participation. The component must occur in the selected records.
For healthy/unresolved evidence use null and unknown. Do not write Markdown or
invent factual descriptions. Software renders the observations directly from
their records, including fallback flags, span operations, exceptions, UTC times,
HTTP statuses and metric samples. Your job is the causal hypothesis and its
supporting record selection. Do not claim an operational action without evidence.
"""


def fields(row):
    try:
        value = json.loads(row.get("line", ""))
        return value if isinstance(value, dict) else {}
    except (ValueError, TypeError):
        return {}


def parse_report(text, evidence, seen):
    text = text.strip()
    if text.startswith("```"):
        text = "\n".join(text.splitlines()[1:-1])
    try:
        report = json.loads(text)
    except ValueError as error:
        raise ValueError("Return only the required JSON diagnosis object.") from error
    if not isinstance(report, dict) or set(report) != set(REPORT_SCHEMA["required"]):
        raise ValueError("Diagnosis must contain exactly the required JSON keys.")
    for key in ("incident", "mechanism", "confidence"):
        if report[key] not in REPORT_SCHEMA["properties"][key]["enum"]:
            raise ValueError("Invalid diagnosis field: " + key)
    if report["component"] is not None and (not isinstance(report["component"], str) or not report["component"].strip()):
        raise ValueError("component must be a nonempty name or null.")
    if not isinstance(report["uncertainty"], str) or len(report["uncertainty"]) > 600:
        raise ValueError("uncertainty must be a short string.")
    refs = report["evidence"]
    if not isinstance(refs, list) or len(refs) > 12:
        raise ValueError("evidence must contain at most 12 record references.")
    if any(evidence.rows.values()) and not refs:
        raise ValueError("Select inspected evidence supporting the hypothesis.")
    names = set()
    for ref in refs:
        if (not isinstance(ref, dict) or set(ref) != {"file", "index"}
                or not isinstance(ref["file"], str) or ref["file"] not in seen or type(ref["index"]) is not int
                or ref["index"] not in seen[ref["file"]]):
            raise ValueError("Diagnosis references an invalid or uninspected record: " + str(ref))
        row = evidence.rows[ref["file"]][ref["index"]]
        if ref["file"] == "metrics.json":
            names.add(row.get("metric", {}).get("service_name"))
        elif ref["file"] == "logs.json":
            decoded = fields(row)
            names.update((row.get("labels", {}).get("service_name"), decoded.get("service.name"),
                          decoded.get("dependency.name")))
        else:
            tags = {tag["key"]: tag.get("value") for tag in row.get("tags", [])}
            names.update((row.get("service_name"), tags.get("dependency.name")))
    if report["component"] is not None and report["component"] not in names:
        raise ValueError("The proposed component must occur in the selected evidence.")
    if report["incident"] != "yes" and report["component"] is not None:
        raise ValueError("Use a null component when an incident is not established.")
    if report["component"] is None and report["mechanism"] != "unknown":
        raise ValueError("Use unknown mechanism when the cause is unresolved.")
    return report


def render_report(report, evidence, seen):
    refs = {(ref["file"], ref["index"]) for ref in report["evidence"]}
    # Show observed failures and fallback work even if the model omits them.
    for index in seen["logs.json"]:
        value = fields(evidence.rows["logs.json"][index])
        if value.get("fallback") is True or value.get("cache_fallback") is True:
            refs.add(("logs.json", index))
    parents, trace_ids = set(), set()
    for index in seen["traces.json"]:
        span = evidence.rows["traces.json"][index]
        tags = {tag["key"]: tag.get("value") for tag in span.get("tags", [])}
        if tags.get("dependency.name") == report["component"] and recorded_error(tags):
            parents.update((span["traceID"], ref.get("spanID")) for ref in span.get("references", []))
            trace_ids.add(span["traceID"])
            refs.add(("traces.json", index))
    for index in seen["traces.json"]:
        span = evidence.rows["traces.json"][index]
        tags = {tag["key"]: tag.get("value") for tag in span.get("tags", [])}
        siblings = any((span["traceID"], ref.get("spanID")) in parents for ref in span.get("references", []))
        if (span["traceID"] in trace_ids and (recorded_error(tags) or "http.route" in tags)
                or siblings and "db.system.name" in tags):
            refs.add(("traces.json", index))
    rows, affected = [], set()
    for file, index in sorted(refs):
        row = evidence.rows[file][index]
        if file == "logs.json":
            value = fields(row)
            service = row.get("labels", {}).get("service_name", value.get("service.name", "unknown"))
            stamp = utc_time(row.get("timestamp_unix_ns"), 1e9)
            facts = {key: value[key] for key in ("event", "operation", "dependency.name", "fallback", "cache_fallback",
                      "http.route", "http.response.status_code", "http.status_code", "status_code", "outcome", "error.type")
                     if key in value}
        elif file == "traces.json":
            tags = {tag["key"]: tag.get("value") for tag in row.get("tags", [])}
            service, stamp = row.get("service_name", "unknown"), utc_time(row.get("startTime"), 1e6)
            facts = {"operation": row.get("operationName"), "duration_ms": row.get("duration", 0) / 1000,
                     "trace_id": row["traceID"], "span_id": row.get("spanID")}
            facts.update({key: tags[key] for key in ("dependency.name", "db.system.name", "http.route",
                          "http.response.status_code", "error", "error.type", "otel.status_code") if key in tags})
            errors = [field.get("value") for event in row.get("logs", []) for field in event.get("fields", [])
                      if field.get("key") == "exception.message"]
            if errors:
                facts["exceptions"] = errors
            if recorded_error(tags):
                affected.add(service)
        else:
            labels = row.get("metric", {})
            service, stamp = labels.get("service_name", "unknown"), None
            analysis = metric_analysis(row, evidence.rows["metrics.json"])
            facts = {"metric": labels.get("__name__"), "labels": labels,
                     "samples": [{"time_utc": utc_time(t), "value": v} for t, v in row.get("values", [])],
                     "analysis": analysis}
        rows.append({"file": file, "index": index, "service": service, "time_utc": stamp, "facts": facts})
    lines = ["# Diagnosis", "", "## Assessment", "",
             "Incident supported: **" + report["incident"] + "**. Confidence: **" + report["confidence"] + "**.", "",
             "Likely cause (model hypothesis): **" + (report["component"] or "unresolved") + "** — "
             + report["mechanism"].replace("_", " ") + ".", "", "## Observed evidence", "",
             "Facts below are rendered from inspected records. Trace timestamps mark span start; durations use milliseconds.", ""]
    for row in rows:
        facts = json.dumps(row["facts"], ensure_ascii=False)
        lines.append(f"- [{row['file']}:{row['index']}] {row['service']}"
                     + (f" at {row['time_utc']}" if row["time_utc"] else "") + ": " + facts)
    lines.extend(["", "## Observed impact", "",
                  "Services with recorded trace errors: " + (", ".join(sorted(affected)) or "none in inspected spans") + ". "
                  "Trace participation alone does not establish impact; absent errors do not prove overall health.",
                  "", "## Uncertainty", "", report["uncertainty"]])
    return "\n".join(lines), rows
