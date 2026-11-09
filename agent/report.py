"""A small, evaluable report contract; causal support still needs human review."""

from typing import Literal
from pydantic import BaseModel, Field


class Claim(BaseModel):
    kind: Literal['observation', 'inference', 'limitation']
    text: str
    query_ids: list[str] = Field(min_length=1)


class DependencyScope(BaseModel):
    service: str
    dependency: str
    operation: str
    parent_rpc_service: str
    parent_rpc_method: str


class Diagnosis(BaseModel):
    classification: Literal['healthy', 'degraded', 'inconclusive']
    summary: str
    mechanism: str
    mechanism_type: Literal['none', 'unresolved', 'operation_latency', 'work_amplification', 'both', 'other'] = 'unresolved'
    localized_service: str = Field(default='', description='Service whose internal dependency operation explains degradation (dependency_scope.service); not the affected ingress route/service. Empty if unknown.')
    dependency_scope: DependencyScope | None = None
    dependency_evidence_query_id: str = ''
    baseline_window: str = ''
    comparison_window: str = ''
    confidence: Literal['low', 'medium', 'high']
    affected_requests: list[str]
    claims: list[Claim] = Field(min_length=1)
    alternatives: list[str]
    limitations: list[str]

    def validate_sources(self, queries):
        for claim in self.claims:
            for ref in claim.query_ids:
                if ref not in queries:
                    raise ValueError(f'Unknown query citation: {ref}')
            if claim.kind != 'limitation' and all(queries[ref]['status'] != 'ok' or queries[ref]['tool'] == 'record_hypothesis' for ref in claim.query_ids):
                raise ValueError('Application observations/inferences require a successful query; errors only support limitations')

    def measurement_problem(self, results):
        if self.classification != 'degraded':
            return None
        ref = self.dependency_evidence_query_id
        seen = set()
        while ref in results and results[ref].get('reused_query_id') and ref not in seen:
            seen.add(ref)
            ref = results[ref]['reused_query_id']
        evidence = results.get(ref, {})
        if evidence.get('tool') != 'compare_dependency' or evidence.get('status') != 'ok':
            return 'Missing compare_dependency population evidence. Measure duration per operation AND operations per parent RPC for the implicated operation in the same windows.'
        if self.dependency_scope is None or evidence.get('scope') != self.dependency_scope.model_dump():
            return 'Report dependency_scope must exactly match the scope of the cited comparison query.'
        rows = evidence.get('windows', [])
        before = next((w for w in rows if w['label'] == self.baseline_window), None)
        after = next((w for w in rows if w['label'] == self.comparison_window), None)
        if not before or not after or before is after:
            return 'Select two distinct labeled windows from the comparison query: baseline_window and comparison_window.'
        from incident import unix_ns
        if unix_ns(before['end_utc']) > unix_ns(after['start_utc']):
            return 'Comparison windows must be disjoint and chronological.'
        if not all(w.get('adequate_coverage') for w in (before, after)):
            return 'Inadequate population coverage: each window needs >=5 operations, >=10 parent RPC requests and usable durations. Try longer windows; samples of cache hits cannot measure database read duration.'
        duration_ratio = after['duration_per_operation_ms'] / before['duration_per_operation_ms'] if before['duration_per_operation_ms'] else None
        work_ratio = after['operations_per_request'] / before['operations_per_request'] if before['operations_per_request'] else None
        # Conservative effect-consistency check, not statistical significance or
        # proof of an underlying operational action. No scenario names are used.
        if self.mechanism_type in ('operation_latency', 'both') and (duration_ratio is None or duration_ratio < 1.5):
            return f'Proposed operation-latency increase is not established: measured duration ratio is {duration_ratio}. Check work per request as a competing explanation, or leave the mechanism unresolved.'
        if self.mechanism_type in ('work_amplification', 'both') and (work_ratio is None or work_ratio < 1.5):
            return f'Proposed work amplification is not established: measured operations/request ratio is {work_ratio}. Check individual operation latency, or leave the mechanism unresolved.'
        return None

    def leave_unresolved(self, reason):
        self.mechanism_type = 'unresolved'
        self.mechanism = 'The differentiating dependency mechanism is unresolved: ' + reason
        self.summary = 'Degradation was detected for ' + (', '.join(self.affected_requests) or 'the reported requests') + '. The differentiating mechanism remains unresolved.'
        self.confidence = 'low'
        references = list(dict.fromkeys(ref for claim in self.claims for ref in claim.query_ids))
        self.claims = [claim for claim in self.claims if claim.kind != 'inference']
        if not self.claims:
            self.claims = [Claim(kind='limitation', text=reason, query_ids=references)]
        self.limitations.append(reason)

    def markdown(self):
        claims = '\n'.join(f'- **{c.kind}:** {c.text} ' + ', '.join(f'[{ref}]' for ref in c.query_ids) for c in self.claims)
        return (f'# Diagnosis: {self.classification}\n\n{self.summary}\n\n'
                f'Confidence: {self.confidence}\n\nMechanism type: {self.mechanism_type}\n\nLocalized service: {self.localized_service or "Not established"}\n\nMechanism: {self.mechanism or "Unresolved"}\n\n'
                f'Affected requests: {", ".join(self.affected_requests) or "Not established"}\n\n'
                f'## Evidence\n\n{claims}\n\n## Alternatives\n\n' +
                '\n'.join(f'- {s}' for s in self.alternatives) + '\n\n## Limitations\n\n' +
                '\n'.join(f'- {s}' for s in self.limitations) + '\n')
