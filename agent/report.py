"""Free-form diagnoses with optional, claim-specific numerical checks.

These checks establish source and arithmetic consistency, not causal correctness
or complete agreement between free-form prose and the declared assertion.
"""

import math
from typing import Literal
from pydantic import BaseModel, Field

from incident import unix_ns


class Comparison(BaseModel):
    query_id: str
    field: Literal['value', 'duration_per_operation_ms', 'operations_per_request'] = Field(
        description='The quantity this claim asserts changed. value is a numeric aggregate or single time series; dependency duration/work fields require compare_dependency population evidence.')
    baseline: str = Field(description='Window label or exact UTC sample timestamp from the cited result.')
    compared: str = Field(description='Later window label or exact UTC sample timestamp from the same result.')
    direction: Literal['increased', 'decreased', 'unchanged']
    relative_tolerance: float = Field(default=.1, ge=0, le=1,
        description='Explicit relative tolerance for unchanged only. Direction checks establish numerical change, not materiality or causality.')

    def problem(self, results):
        ref, seen = self.query_id, set()
        while ref in results and results[ref].get('reused_query_id') and ref not in seen:
            seen.add(ref)
            ref = results[ref]['reused_query_id']
        source = results.get(ref, {})
        if source.get('status') != 'ok' or source.get('partial'):
            return 'The numerical claim needs a successful, complete result.'
        if self.field != 'value' and source.get('tool') != 'compare_dependency':
            return f'{self.field} requires population measurements of that quantity, not a trace sample or overall RPC duration.'
        if 'windows' in source:
            rows = source['windows']
            before = [row for row in rows if row['label'] == self.baseline]
            after = [row for row in rows if row['label'] == self.compared]
            if len(before) != 1 or len(after) != 1 or self.baseline == self.compared:
                return 'Select two distinct, unambiguous window labels from the cited result.'
            before, after = before[0], after[0]
            if unix_ns(before['end_utc']) > unix_ns(after['start_utc']):
                return 'Numerical comparison windows must be chronological and disjoint.'
            if before.get('warnings') or after.get('warnings'):
                return 'Resolve the backend warnings before asserting this numerical comparison.'
            if self.field != 'value' and not all(row.get('adequate_coverage') for row in (before, after)):
                return 'This dependency comparison lacks sufficient operation/request coverage for the asserted quantity.'
            values = [before.get(self.field), after.get(self.field)]
        elif self.field == 'value' and len(source.get('series', [])) == 1:
            samples = source['series'][0].get('samples', [])
            try:
                lower, upper = unix_ns(self.baseline), unix_ns(self.compared)
                if lower >= upper:
                    return 'Numerical sample comparisons must be chronological and distinct.'
                before = [v for stamp, v in samples if unix_ns(stamp) == lower]
                after = [v for stamp, v in samples if unix_ns(stamp) == upper]
            except ValueError:
                return 'Use exact UTC timestamps from the cited numerical series.'
            if len(before) != 1 or len(after) != 1:
                return 'Both timestamps must identify actual samples in the cited series.'
            values = [before[0], after[0]]
        else:
            return 'Use numerical aggregate windows or one unambiguous numerical time series for this comparison.'
        try:
            if any(v is None or isinstance(v, bool) for v in values):
                raise ValueError('Missing numeric value')
            before, after = map(float, values)
            if not all(math.isfinite(v) for v in (before, after)):
                raise ValueError('Nonfinite value')
        except (TypeError, ValueError):
            return 'Missing/nonfinite numerical values are unknown, not zero or evidence of no change.'
        if self.direction == 'increased' and not after > before:
            return f'The cited quantity did not increase ({before} -> {after}).'
        if self.direction == 'decreased' and not after < before:
            return f'The cited quantity did not decrease ({before} -> {after}).'
        if self.direction == 'unchanged' and abs(after - before) > self.relative_tolerance * abs(before):
            return f'The cited quantity changed beyond the declared tolerance ({before} -> {after}).'
        return None


class Claim(BaseModel):
    kind: Literal['observation', 'inference', 'limitation']
    text: str
    query_ids: list[str] = Field(min_length=1)
    comparison: Comparison | None = Field(default=None,
        description='Attach when asserting a numerical change or stability. Qualitative facts and causal explanations can cite appropriate logs/traces without a numerical comparison. Select the quantity actually asserted; this does not mechanically verify the prose.')


class Diagnosis(BaseModel):
    classification: Literal['healthy', 'degraded', 'inconclusive']
    summary: str
    mechanism: str = Field(description='Explain the supported cause in your own words, or state what remains unresolved. There is no fixed list of causes.')
    localized_service: str = Field(default='', description='Service implicated by the evidence; empty if unknown. Distinguish the affected entrypoint from the service implicated in the cause.')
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
            if claim.comparison and claim.comparison.query_id not in claim.query_ids:
                raise ValueError('A comparison must reference a query cited by its own claim')
            if claim.kind != 'limitation' and all(queries[ref]['status'] != 'ok' or queries[ref]['tool'] == 'record_hypothesis' for ref in claim.query_ids):
                raise ValueError('Application observations/inferences require a successful query; errors only support limitations')

    def claim_problems(self, results):
        return [{'claim_index': i, 'reason': reason} for i, claim in enumerate(self.claims)
                if claim.comparison and (reason := claim.comparison.problem(results))]

    def leave_claims_unverified(self, problems):
        invalid = {p['claim_index'] for p in problems}
        reasons = [f"Claim {p['claim_index'] + 1}: {p['reason']}" for p in problems]
        references = list(dict.fromkeys(ref for i, claim in enumerate(self.claims) if i in invalid for ref in claim.query_ids))
        self.claims = [claim for i, claim in enumerate(self.claims) if i not in invalid]
        self.claims.append(Claim(kind='limitation', text='Some numerical claims could not be verified: ' + ' '.join(reasons), query_ids=references))
        self.confidence = 'low'
        self.mechanism = 'The cause remains unresolved because some supporting numerical claims could not be verified.'
        self.summary = f'The investigation classified the reported behavior as {self.classification}; some proposed findings remain unverified.'
        self.limitations.extend(reasons)

    def markdown(self):
        claims = '\n'.join(f'- **{c.kind}:** {c.text} ' + ', '.join(f'[{ref}]' for ref in c.query_ids) for c in self.claims)
        return (f'# Diagnosis: {self.classification}\n\n{self.summary}\n\n'
                f'Confidence: {self.confidence}\n\nLocalized service: {self.localized_service or "Not established"}\n\nMechanism: {self.mechanism or "Unresolved"}\n\n'
                f'Affected requests: {", ".join(self.affected_requests) or "Not established"}\n\n'
                f'## Evidence\n\n{claims}\n\n## Alternatives\n\n' +
                '\n'.join(f'- {s}' for s in self.alternatives) + '\n\n## Limitations\n\n' +
                '\n'.join(f'- {s}' for s in self.limitations) + '\n')
