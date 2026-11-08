"""Derived observation helpers; no model, scenario, or control-file knowledge."""

import datetime


def recorded_error(tags):
    return (tags.get("error") is True or bool(tags.get("error.type"))
            or str(tags.get("otel.status_code", "")).upper() == "ERROR"
            or str(tags.get("rpc.grpc.status_code", "0")) not in ("0", "", "None")
            or str(tags.get("http.response.status_code", "")).startswith("5"))


def utc_time(value, units=1):
    try:
        return datetime.datetime.fromtimestamp(float(value) / units, datetime.timezone.utc).isoformat(
            timespec="milliseconds").replace("+00:00", "Z")
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def metric_analysis(row, series):
    labels = row.get("metric", {})
    name = labels.get("__name__", "")
    values = row.get("values", [])
    analysis = {"samples_utc": [{"time": utc_time(stamp), "value": value} for stamp, value in values]}
    if not name.endswith(("_total", "_count", "_bucket", "_duration_seconds_sum")):
        return analysis
    analysis["kind"] = "cumulative_counter"
    analysis["note"] = ("Use changes between samples, not absolute totals. First positive sample is not onset. "
                        "Cumulative duration sums do not establish latency; use paired sum/count deltas.")
    changes = []
    try:
        for (t0, v0), (t1, v1) in zip(values, values[1:]):
            delta = float(v1) - float(v0)
            changes.append({"start_utc": utc_time(t0), "end_utc": utc_time(t1),
                            "delta": delta if delta >= 0 else None, "reset": delta < 0})
    except (TypeError, ValueError):
        return analysis
    analysis["changes_between_samples"] = changes
    if name.endswith("_duration_seconds_sum"):
        count_labels = {**labels, "__name__": name[:-4] + "_count"}
        count_row = next((item for item in series if item.get("metric") == count_labels), None)
        if count_row:
            try:
                counts = {stamp: float(value) for stamp, value in count_row.get("values", [])}
                intervals = []
                for (t0, v0), (t1, v1) in zip(values, values[1:]):
                    if t0 not in counts or t1 not in counts:
                        continue
                    delta_sum, delta_count = float(v1) - float(v0), counts[t1] - counts[t0]
                    if delta_sum >= 0 and delta_count > 0:
                        intervals.append({"start_utc": utc_time(t0), "end_utc": utc_time(t1),
                                          "requests": delta_count, "mean_ms": 1000 * delta_sum / delta_count})
                analysis["mean_duration_intervals"] = intervals
                analysis["paired_count_labels"] = count_labels
                analysis["note"] += " Means are not percentiles and cover only the selected label set."
            except (TypeError, ValueError):
                pass
    return analysis
