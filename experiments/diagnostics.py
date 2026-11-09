"""Evidence-derived measurements for the paired latency experiments.

This module never reads fault journals. Its checks establish that the intended
behavior occurred; injected actions alone do not make a valid incident.
"""

import json
import math


def distribution(values):
    values = sorted(values)
    return {"count": len(values), "mean_ms": sum(values) / len(values) if values else None,
            "p95_ms": values[math.ceil(.95 * len(values)) - 1] if values else None}


def profile_observations(phases, logs, traces):
    summaries = {}
    exported_ids = {trace["traceID"] for trace in traces}
    for phase, bounds in phases.items():
        if phase not in ("baseline", "incident", "recovery"):
            continue
        lower, upper = bounds["start_unix_ns"], bounds["end_unix_ns"]
        lookups, requested, misses = 0, 0, 0
        for row in logs:
            if not lower <= int(row["timestamp_unix_ns"]) < upper:
                continue
            try:
                fields = json.loads(row["line"])
            except (ValueError, TypeError):
                continue
            if (not isinstance(fields, dict) or fields.get("event") != "profile.lookup.completed"
                    or fields.get("trace_id") not in exported_ids):
                continue
            lookups += 1
            requested += fields.get("requested_hotel_count", 0)
            misses += fields.get("cache_miss_hotel_count", 0)
        durations = []
        for trace in traces:
            for span in trace["spans"]:
                if (span["operationName"] == "mongo_profile"
                        and lower <= span["startTime"] * 1000 < upper
                        and trace["processes"][span["processID"]]["serviceName"] == "profile"):
                    durations.append(span["duration"] / 1000)
        summaries[phase] = {
            "profile_lookups": lookups, "requested_profiles": requested,
            "cache_misses": misses, "cache_miss_fraction": misses / requested if requested else None,
            "database_reads_per_lookup": len(durations) / lookups if lookups else None,
            "database_read_duration": distribution(durations),
        }
    return summaries


def latency_increased(before, during):
    # Report both measures: frequency changes can move the mean while leaving
    # p95 unchanged when the baseline already contains periodic cold reads.
    tail = (before.get("requests", 0) >= 100 and during.get("requests", 0) >= 100
            and before.get("p99_ms") is not None and during.get("p99_ms") is not None
            and during["p99_ms"] > before["p99_ms"] * 1.5 and during["p99_ms"] - before["p99_ms"] > 20)
    return ((during["mean_ms"] > before["mean_ms"] * 1.3 and during["mean_ms"] - before["mean_ms"] > 2)
            or (during["p95_ms"] > before["p95_ms"] * 1.5 and during["p95_ms"] - before["p95_ms"] > 10) or tail)


def diagnostic_checks(scenario, profile, http_by_route, available):
    checks = {"incident_targets_available": available}
    checks["routes_remain_successful"] = all(
        http_by_route.get(route, {}).get(phase, {}).get("success_rate", 0) >= .95
        for route in ("/hotels", "/restaurants") for phase in ("baseline", "incident", "recovery"))
    checks["profile_evidence_sufficient"] = all(
        profile[phase]["profile_lookups"] >= 5 and profile[phase]["database_read_duration"]["count"] >= 5
        for phase in ("baseline", "incident", "recovery"))
    hotels = http_by_route.get("/hotels", {})
    enough_http = all(hotels.get(phase, {}).get("requests", 0) >= 10
                      for phase in ("baseline", "incident", "recovery"))
    checks["hotel_latency_samples_sufficient"] = enough_http
    checks["hotel_latency_increased"] = enough_http and latency_increased(hotels["baseline"], hotels["incident"])
    checks["hotel_latency_recovers"] = enough_http and (
        hotels["recovery"]["mean_ms"] <= hotels["baseline"]["mean_ms"] * 2 + 10
        and (hotels["recovery"]["mean_ms"] < hotels["incident"]["mean_ms"]
             or (all(hotels[phase].get("p99_ms") is not None for phase in ("baseline", "incident", "recovery"))
                 and hotels["recovery"]["p99_ms"] < hotels["incident"]["p99_ms"] * .75
                 and hotels["recovery"]["p99_ms"] <= hotels["baseline"]["p99_ms"] * 2 + 20)))
    before, during = profile["baseline"], profile["incident"]
    if scenario == "profile-cache-churn":
        checks["cache_miss_amplification"] = (
            before["cache_miss_fraction"] is not None and during["cache_miss_fraction"] is not None
            and during["cache_miss_fraction"] > before["cache_miss_fraction"] * 2
            and during["cache_miss_fraction"] - before["cache_miss_fraction"] > .2)
        checks["database_work_amplification"] = (
            before["database_reads_per_lookup"] is not None and during["database_reads_per_lookup"] is not None
            and during["database_reads_per_lookup"] > before["database_reads_per_lookup"] * 2)
    else:
        before_db, during_db = before["database_read_duration"], during["database_read_duration"]
        checks["database_reads_slower"] = (
            before_db["count"] >= 5 and during_db["count"] >= 5
            and during_db["p95_ms"] > before_db["p95_ms"] * 1.5
            and during_db["p95_ms"] - before_db["p95_ms"] > 10)
        checks["no_cache_miss_amplification"] = (
            before["cache_miss_fraction"] is not None and during["cache_miss_fraction"] is not None
            and during["cache_miss_fraction"] <= before["cache_miss_fraction"] + .2)
    return checks


def control_checks(routes):
    enough = bool(routes) and all(v.get('requests', 0) >= 100 for values in routes.values() for v in values.values())
    return {'route_samples_sufficient': enough,
            'no_route_latency_regression': enough and all(
                values[phase]['mean_ms'] <= values['baseline']['mean_ms'] * 1.3 + 2
                and not latency_increased(values['baseline'], values[phase])
                for values in routes.values() for phase in ('incident', 'recovery'))}


def transfer_checks(scenario, phases, stats, routes, series, available):
    checks = {'incident_targets_available': available,
              'routes_remain_successful': all(v.get('success_rate', 0) >= .95 for values in routes.values() for v in values.values())}
    if scenario == 'workload-mix':
        checks.update(control_checks(routes))
        before = routes.get('/hotels', {}).get('baseline', {}).get('requests', 0) / max(1, stats['baseline']['requests'])
        during = routes.get('/hotels', {}).get('incident', {}).get('requests', 0) / max(1, stats['incident']['requests'])
        checks['traffic_composition_changed'] = during - before > .5
        return checks

    def samples(name, phase):
        bounds = phases[phase]
        return sorted((stamp, float(value)) for row in series
                      if row['metric'].get('__name__') == name and row['metric'].get('service_name') == 'frontend'
                      for stamp, value in row['values']
                      if bounds['start_unix_ns']/1e9 <= stamp <= bounds['end_unix_ns']/1e9)

    def rate(phase):
        rows = samples('cgroup_cpu_throttled_seconds_total', phase)
        return (rows[-1][1] - rows[0][1]) / (rows[-1][0] - rows[0][0]) if len(rows) >= 2 and rows[-1][0] > rows[0][0] else None

    before, during, after = (rate(p) for p in ('baseline', 'incident', 'recovery'))
    limits = samples('cgroup_cpu_limit_cores', 'incident')
    checks['cpu_budget_observed'] = any(abs(value - .05) < .0001 for _, value in limits)
    checks['cpu_throttling_increased'] = before is not None and during is not None and during > before + .01
    checks['cpu_throttling_recovers'] = after is not None and during is not None and after < during * .5 + .01
    # The reported symptom is route-conditioned. Aggregate latency can hide a
    # regression affecting just one route or a small fraction of its requests.
    enough = bool(routes) and all(v.get('requests', 0) >= 100 for values in routes.values() for v in values.values())
    checks['route_samples_sufficient'] = enough
    checks['request_latency_increased'] = enough and any(latency_increased(v['baseline'], v['incident']) for v in routes.values())
    checks['request_latency_recovers'] = enough and all(not latency_increased(v['baseline'], v['recovery']) for v in routes.values())
    return checks
