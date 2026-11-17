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


def phase_samples(series, phases, phase, name, **labels):
    """Samples per matching series inside one phase; labels must match exactly."""
    bounds = phases[phase]
    rows = []
    for row in series:
        metric = row['metric']
        if metric.get('__name__') != name or any(metric.get(k) != v for k, v in labels.items()):
            continue
        values = sorted((stamp, float(value)) for stamp, value in row['values']
                        if bounds['start_unix_ns'] / 1e9 <= stamp <= bounds['end_unix_ns'] / 1e9)
        if values:
            rows.append(values)
    return rows


def counter_increase(series, phases, phase, name, **labels):
    """Summed counter increase across matching series; a series absent in the phase adds nothing."""
    return sum(values[-1][1] - values[0][1] for values in phase_samples(series, phases, phase, name, **labels) if len(values) >= 2)


def counter_rate(series, phases, phase, name, **labels):
    rows = [values for values in phase_samples(series, phases, phase, name, **labels) if len(values) >= 2 and values[-1][0] > values[0][0]]
    return sum((v[-1][1] - v[0][1]) / (v[-1][0] - v[0][0]) for v in rows) if rows else None


def duration_mean_ms(series, phases, phase, base, **labels):
    count = counter_increase(series, phases, phase, base + '_count', **labels)
    return counter_increase(series, phases, phase, base + '_sum', **labels) / count * 1000 if count else None


def route_latency_checks(routes):
    # The reported symptom is route-conditioned. Aggregate latency can hide a
    # regression affecting just one route or a small fraction of its requests.
    enough = bool(routes) and all(v.get('requests', 0) >= 100 for values in routes.values() for v in values.values())
    return {'route_samples_sufficient': enough,
            'request_latency_increased': enough and any(latency_increased(v['baseline'], v['incident']) for v in routes.values()),
            'request_latency_recovers': enough and all(not latency_increased(v['baseline'], v['recovery']) for v in routes.values())}


def cpu_checks(series, phases, service, cores, prefix='cpu'):
    before, during, after = (counter_rate(series, phases, p, 'cgroup_cpu_throttled_seconds_total', service_name=service)
                             for p in ('baseline', 'incident', 'recovery'))
    limits = [value for values in phase_samples(series, phases, 'incident', 'cgroup_cpu_limit_cores', service_name=service)
              for _, value in values]
    return {prefix + '_budget_observed': any(abs(value - cores) < .0001 for value in limits),
            prefix + '_throttling_increased': before is not None and during is not None and during > before + .01,
            prefix + '_throttling_recovers': after is not None and during is not None and after < during * .5 + .01}


def rate_dependency_checks(scenario, phases, series):
    def mean(phase):
        return duration_mean_ms(series, phases, phase, 'dependency_operation_duration_seconds',
                                service_name='rate', dependency_operation='memcached_get_multi_rate')

    def reads_per_call(phase):
        calls = counter_increase(series, phases, phase, 'rpc_server_call_duration_seconds_count', service_name='rate')
        reads = counter_increase(series, phases, phase, 'dependency_operation_duration_seconds_count',
                                 service_name='rate', dependency_operation='mongo_rate')
        return reads / calls if calls else None

    before, during, after = (reads_per_call(p) for p in ('baseline', 'incident', 'recovery'))
    database = {'rate_database_reads_measured': None not in (before, during, after)}
    if scenario == 'rate-cache-churn':
        database['rate_database_work_amplified'] = during is not None and before is not None and during > before + .3
        database['rate_database_work_recovers'] = after is not None and during is not None and after < during * .5
        return database
    cache = (mean('baseline'), mean('incident'), mean('recovery'))
    return {**database,
            'rate_cache_reads_slower': None not in cache[:2] and cache[1] > cache[0] * 1.5 and cache[1] - cache[0] > 10,
            'rate_cache_reads_recover': None not in cache and cache[2] < cache[1] * .5,
            'no_rate_database_amplification': during is not None and before is not None and during <= before + .1}


def policy_checks(scenario, phases, series, params):
    phases_of = ('baseline', 'incident', 'recovery')
    if scenario == 'geo-extra-computation':
        own = [duration_mean_ms(series, phases, p, 'rpc_server_call_duration_seconds', service_name='geo') for p in phases_of]
        cpu = [counter_rate(series, phases, p, 'cgroup_cpu_usage_seconds_total', service_name='geo') for p in phases_of]
        throttle = [counter_rate(series, phases, p, 'cgroup_cpu_throttled_seconds_total', service_name='geo') for p in phases_of]
        def geo_calls_per_search(phase):
            searches = counter_increase(series, phases, phase, 'rpc_server_call_duration_seconds_count',
                                        service_name='search', rpc_method='search.Search/Nearby')
            calls = counter_increase(series, phases, phase, 'rpc_client_call_duration_seconds_count',
                                     service_name='search', rpc_method='geo.Geo/Nearby')
            return calls / searches if searches else None
        calls = [geo_calls_per_search(p) for p in phases_of]
        return {'geo_time_increased': None not in own[:2] and own[1] >= own[0] + params['value'] * .5,
                'geo_time_recovers': None not in own and own[2] < own[0] + params['value'] * .25,
                'geo_cpu_increased': None not in cpu[:2] and cpu[1] > cpu[0] * 1.5 + .05,
                'geo_not_cpu_throttled': throttle[1] is None or throttle[1] <= (throttle[0] or 0) + .01,
                'geo_calls_per_search_unchanged': None not in calls[:2] and abs(calls[1] - calls[0]) <= .2}
    if scenario == 'search-duplicate-rates':
        def calls_per_search(phase):
            searches = counter_increase(series, phases, phase, 'rpc_server_call_duration_seconds_count',
                                        service_name='search', rpc_method='search.Search/Nearby')
            calls = counter_increase(series, phases, phase, 'rpc_client_call_duration_seconds_count',
                                     service_name='search', rpc_method='rate.Rate/GetRates')
            return calls / searches if searches else None
        before, during, after = (calls_per_search(p) for p in phases_of)
        rate_time = [duration_mean_ms(series, phases, p, 'rpc_server_call_duration_seconds', service_name='rate') for p in phases_of]
        return {'rate_calls_per_search_amplified': None not in (before, during) and during >= before + (params['value'] - 1) * .5,
                'rate_calls_per_search_recover': None not in (during, after) and after <= before + .5 if before is not None else False,
                'rate_time_per_call_unchanged': None not in rate_time[:2] and rate_time[1] <= rate_time[0] * 1.5 + 2}
    own = [duration_mean_ms(series, phases, p, 'rpc_server_call_duration_seconds', service_name='reservation') for p in phases_of]
    deps = [duration_mean_ms(series, phases, p, 'dependency_operation_duration_seconds', service_name='reservation') for p in phases_of]
    throttle = [counter_rate(series, phases, p, 'cgroup_cpu_throttled_seconds_total', service_name='reservation') for p in phases_of]
    return {'reservation_time_increased': None not in own[:2] and own[1] >= own[0] * 1.5 and own[1] - own[0] >= 5,
            'reservation_time_recovers': None not in own and own[2] < own[1] * .5 + 1,
            'reservation_dependencies_unchanged': None not in deps[:2] and deps[1] <= deps[0] * 1.5 + 2,
            'reservation_not_cpu_throttled': throttle[1] is None or throttle[1] <= (throttle[0] or 0) + .01}


def transfer_checks(scenario, phases, stats, routes, series, available, params=None, decoy=None):
    params = params or {}
    from faults import SCENARIOS
    definition = SCENARIOS.get(scenario, {})
    target = definition.get('target') or 'frontend'
    scenario = definition.get('family', scenario)
    checks = {'incident_targets_available': available,
              'routes_remain_successful': all(v.get('success_rate', 0) >= .95 for values in routes.values() for v in values.values())}
    if decoy:
        checks.update(cpu_checks(series, phases, decoy['target'], decoy['cpu_quota'] / 100000, 'decoy'))
    if scenario in ('workload-mix', 'review-decoy-control'):
        checks.update(control_checks(routes))
        if scenario == 'workload-mix':
            before = routes.get('/hotels', {}).get('baseline', {}).get('requests', 0) / max(1, stats['baseline']['requests'])
            during = routes.get('/hotels', {}).get('incident', {}).get('requests', 0) / max(1, stats['incident']['requests'])
            checks['traffic_composition_changed'] = during - before > .5
        return checks
    if scenario in ('search-duplicate-rates', 'reservation-lock-contention', 'geo-extra-computation'):
        checks.update(policy_checks(scenario, phases, series, params))
    elif scenario.startswith('rate-'):
        checks.update(rate_dependency_checks(scenario, phases, series))
    else:
        checks.update(cpu_checks(series, phases, target, params.get('cpu_quota', 5000) / 100000))

    checks.update(route_latency_checks(routes))
    return checks
