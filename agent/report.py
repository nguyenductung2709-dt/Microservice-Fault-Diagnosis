"""Free-form diagnoses with optional, claim-specific numerical checks.

These checks establish source and arithmetic consistency, not causal correctness
or complete agreement between free-form prose and the declared assertion.
"""

from typing import Literal
from pydantic import BaseModel, Field

from evidence import Comparison


class Claim(BaseModel):
    kind: Literal['observation', 'inference', 'limitation']
    text: str
    query_ids: list[str] = Field(min_length=1)
    comparison: Comparison | None = Field(default=None,
        description='Attach when asserting a numerical change or stability. Qualitative facts and causal explanations can cite appropriate logs/traces without a numerical comparison. Select the quantity actually asserted; this does not mechanically verify the prose.')


class Diagnosis(BaseModel):
    classification: Literal['healthy', 'degraded', 'inconclusive'] = Field(
        description='degraded: relevant evidence supports a regression/objective breach, with cause possibly unresolved. '
                    'healthy: relevant population evidence over time supports normal performance for the reported symptom. '
                    'inconclusive: insufficient coverage, reference or measurements. Success-only evidence cannot rule out a latency incident.')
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

    def leave_cause_unresolved(self, reason):
        self.confidence = 'low'
        self.mechanism = 'The likely cause remains unresolved: ' + reason
        self.summary = f'The investigation classified the observed behavior as {self.classification}; its cause remains unresolved.'
        self.limitations.append(reason)
        for claim in self.claims:
            if claim.kind == 'inference':
                claim.kind = 'limitation'
                claim.text = 'Unverified proposed inference: ' + claim.text
