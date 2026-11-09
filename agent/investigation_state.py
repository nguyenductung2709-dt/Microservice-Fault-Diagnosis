"""Explicit questions, predictions and evidence assessments; no cause taxonomy."""

from typing import Literal
from pydantic import BaseModel, ConfigDict, Field
from evidence import Comparison, MeasurementPlan, PopulationFilter, Quantity, comparison_intervals


class Assessment(BaseModel):
    model_config = ConfigDict(extra='forbid')
    query_id: str
    hypothesis_id: str
    outcome: Literal['supports', 'contradicts', 'inconclusive']
    finding: str = Field(min_length=1, description='Observed result and what it means for this hypothesis. Not a claim of causal proof.')
    comparison: Comparison | None = Field(default=None, description='For numerical supports/contradicts, provide a validated change comparison with a typed measurement. None for discovery, qualitative examples or inconclusive evidence.')


class QueryIntent(BaseModel):
    model_config = ConfigDict(extra='forbid')
    question: str = Field(min_length=1)
    hypothesis_ids: list[str] = Field(description='Existing hypotheses tested by this query; [] during initial triage only.')
    prediction: str = Field(min_length=1, description='What result would support or weaken these explanations?')
    assessments: list[Assessment] = Field(description='Interpret prior query results here before requesting the next measurement. [] if none pending.')
    measurements: list[MeasurementPlan] = Field(default_factory=list, description='Quantities, entities, units, filters and intervals this query tests; [] for schema discovery or qualitative samples.')


class CausalTest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    kind: Literal['quantitative', 'qualitative']
    leading_hypothesis_id: str
    supporting_query_id: str
    alternative_hypothesis_id: str
    contradicting_query_id: str
    explanation: str = Field(min_length=1, description='Why these measured results distinguish the leading explanation from this alternative. State limitations; this is not proof of causal truth.')


class HypothesisPrediction(BaseModel):
    model_config = ConfigDict(extra='forbid')
    kind: Literal['quantitative', 'qualitative']
    entity: str = Field(min_length=1)
    quantity: Quantity
    population: list[PopulationFilter]
    direction: Literal['increased', 'decreased', 'unchanged', 'observed']


class InvestigationState:
    def __init__(self, hypotheses):
        self.hypotheses = hypotheses
        self.measurements = {}
        self.assessments = {}
        self.history = []
        self.sources = {}

    def pending(self, before_turn=None):
        return [{'query_id': ref, 'hypothesis_ids': [h for h in m['hypothesis_ids'] if (ref, h) not in self.assessments],
                 'question': m['question'], 'prediction': m['prediction'], 'status': m['status'],
                 'measurements': m.get('measurements', []), 'evidence': m.get('evidence', {})}
                for ref, m in self.measurements.items()
                if (before_turn is None or m['turn'] < before_turn)
                and any((ref, h) not in self.assessments for h in m['hypothesis_ids'])]

    def validate_assessments(self, assessments):
        seen = set()
        for a in assessments:
            measurement = self.measurements.get(a.query_id)
            typed_reanalysis = a.comparison is not None and measurement and measurement.get('evidence', {}).get('kind') in ('population', 'numeric_series')
            if (not measurement or a.hypothesis_id not in self.hypotheses
                    or (not measurement['triage'] and measurement['status'] == 'ok' and not typed_reanalysis
                        and a.hypothesis_id not in measurement['hypothesis_ids'])):
                raise ValueError(f'{a.query_id} was not a measurement of {a.hypothesis_id}')
            if measurement['status'] != 'ok' and a.outcome != 'inconclusive':
                raise ValueError('Failed telemetry queries support only an inconclusive assessment')
            evidence = measurement.get('evidence', {})
            if a.outcome != 'inconclusive' and evidence.get('kind') == 'discovery':
                raise ValueError('Schema discovery establishes available names, not causal support or contradiction; assess it as inconclusive')
            if a.outcome != 'inconclusive' and evidence.get('kind') in ('population', 'numeric_series'):
                if not a.comparison or not a.comparison.measurement:
                    raise ValueError('Numerical hypothesis evidence needs a comparison with entity, quantity, units, population and windows')
                if a.comparison.query_id != a.query_id:
                    raise ValueError('Assessment comparison must cite its own query')
                if problem := a.comparison.problem(self.sources):
                    raise ValueError(problem)
                if problem := self.prediction_problem(a):
                    raise ValueError(problem)
                if not measurement['triage']:
                    declared = a.comparison.measurement
                    def signature(plan):
                        return plan.entity, plan.quantity, plan.units
                    candidates = [MeasurementPlan.model_validate(p) for p in measurement['measurements']]
                    if not any(signature(p) == signature(declared) and
                               set((f.field, f.value) for f in p.population) <= set((f.field, f.value) for f in declared.population) and
                               a.comparison.model_copy(update={'measurement': p.model_copy(update={'population': declared.population})}).problem(self.sources) is None for p in candidates):
                        raise ValueError('The assessed quantity/scope/window was not requested; use inconclusive or request the intended measurement')
            if (a.query_id, a.hypothesis_id) in seen:
                raise ValueError('Assess each query/hypothesis pair once per update')
            seen.add((a.query_id, a.hypothesis_id))

    def prediction_problem(self, assessment):
        raw = self.hypotheses[assessment.hypothesis_id].get('prediction')
        if not raw:
            return None  # Final causal tests require a prediction; exploratory assessments can precede it.
        prediction = HypothesisPrediction.model_validate(raw)
        comparison = assessment.comparison
        if prediction.kind != 'quantitative' or not comparison or not comparison.measurement:
            return 'A numerical assessment must test a quantitative hypothesis prediction.'
        if prediction.direction == 'observed':
            return 'A quantitative prediction needs increased, decreased or unchanged, not observed.'
        measured = comparison.measurement
        if prediction.entity != measured.entity or prediction.quantity != measured.quantity:
            return 'This quantity does not test the hypothesis prediction. Slower requests do not establish slower individual operations.'
        if not set((f.field, f.value) for f in prediction.population) <= set((f.field, f.value) for f in measured.population):
            return 'This population does not test the predicted service/dependency scope.'
        agrees = comparison.direction == prediction.direction
        if (assessment.outcome == 'supports') != agrees:
            return 'The measured direction does not justify this support/contradiction assessment of the prediction.'
        return None

    def apply_assessments(self, assessments):
        self.validate_assessments(assessments)
        for a in assessments:
            key = (a.query_id, a.hypothesis_id)
            if self.assessments.get(key) == a.model_dump():
                continue
            self.assessments[key] = a.model_dump()
            measurement = self.measurements[a.query_id]
            if a.hypothesis_id not in measurement['hypothesis_ids']:
                measurement['hypothesis_ids'].append(a.hypothesis_id)
            basis = ('triage_interpretation' if measurement['triage'] else 'prediction_test'
                     if a.hypothesis_id in measurement['planned_hypothesis_ids'] else 'retrospective_interpretation')
            self.history.append({**a.model_dump(), 'basis': basis})
            hypothesis = self.hypotheses[a.hypothesis_id]
            for field in ('supporting_queries', 'contradicting_queries', 'inconclusive_queries'):
                hypothesis[field] = [q for q in hypothesis.get(field, []) if q != a.query_id]
            field = {'supports': 'supporting_queries', 'contradicts': 'contradicting_queries',
                     'inconclusive': 'inconclusive_queries'}[a.outcome]
            hypothesis[field].append(a.query_id)
            hypothesis['latest_finding'] = a.finding

    def prepare_query(self, raw, turn):
        if raw is None:
            if self.hypotheses:
                raise ValueError('Include investigation.question, hypothesis_ids, prediction and assessments with this query')
            return None  # Legacy direct callers can still perform initial triage.
        intent = QueryIntent.model_validate(raw)
        if any(h not in self.hypotheses for h in intent.hypothesis_ids):
            raise ValueError('Query intent must reference existing hypothesis IDs')
        if self.hypotheses and not intent.hypothesis_ids:
            raise ValueError('After planning, link each query to a hypothesis it can distinguish')
        if len(set(intent.hypothesis_ids)) != len(intent.hypothesis_ids):
            raise ValueError('Use distinct hypothesis IDs')
        self.validate_assessments(intent.assessments)
        covered = set(self.assessments) | {(a.query_id, a.hypothesis_id) for a in intent.assessments}
        missing = [(p['query_id'], h) for p in self.pending(before_turn=turn)
                   for h in p['hypothesis_ids'] if h in intent.hypothesis_ids and (p['query_id'], h) not in covered]
        if missing:
            raise ValueError(f'Assess prior measurements before querying again: {missing}. Include assessments in this same call; failed/irrelevant evidence can be inconclusive.')
        self.apply_assessments(intent.assessments)
        return intent

    def measured(self, ref, intent, turn, status, reused_query_id=None, result=None):
        if result is not None:
            self.sources[ref] = result
        if intent:
            self.measurements[ref] = {**intent.model_dump(exclude={'assessments'}), 'turn': turn,
                                      'triage': not intent.hypothesis_ids,
                                      'planned_hypothesis_ids': list(intent.hypothesis_ids),
                                      'status': status, 'reused_query_id': reused_query_id}
            if result is not None:
                source = self.sources.get(reused_query_id, result) if reused_query_id else result
                self.measurements[ref]['evidence'] = source.get('evidence', {})
            kind = self.measurements[ref].get('evidence', {}).get('kind')
            if status != 'ok' or kind == 'discovery':
                self.apply_assessments([Assessment(query_id=ref,hypothesis_id=h,outcome='inconclusive',
                    finding='Query failed; no usable causal evidence.' if status != 'ok' else 'Catalog/schema context only; no causal measurement.')
                    for h in intent.hypothesis_ids])

    def snapshot(self):
        return {'measurements': self.measurements, 'assessments': self.history, 'pending': self.pending(),
                'note': 'Predictions and assessments are model judgments linked to telemetry receipts, not independent causal verification.'}

    def causal_problem(self, test):
        if not test:
            return 'No distinguishing causal test was supplied.'
        if test.leading_hypothesis_id == test.alternative_hypothesis_id:
            return 'The leading explanation and tested alternative must be distinct hypotheses.'
        comparisons = []
        for ref, hypothesis, outcome in ((test.supporting_query_id, test.leading_hypothesis_id, 'supports'),
                                         (test.contradicting_query_id, test.alternative_hypothesis_id, 'contradicts')):
            assessment = self.assessments.get((ref, hypothesis))
            if not assessment or assessment['outcome'] != outcome:
                return f'{ref} must have a validated {outcome} assessment for {hypothesis}.'
            evidence = self.measurements[ref].get('evidence', {})
            prediction = self.hypotheses[hypothesis].get('prediction')
            if not prediction or prediction['kind'] != test.kind:
                return 'Record a measurable prediction for each hypothesis before claiming a supported cause.'
            if test.kind == 'quantitative' and (not assessment.get('comparison') or not assessment['comparison'].get('measurement')):
                return 'A quantitative mechanism needs typed population comparisons, not a trace example or catalog.'
            if test.kind == 'quantitative':
                comparison = Comparison.model_validate(assessment['comparison'])
                if problem := comparison.problem(self.sources):
                    return problem
                if problem := self.prediction_problem(Assessment.model_validate(assessment)):
                    return problem
                if outcome == 'supports' and comparison.measurement.quantity in ('duration_per_request', 'duration_per_event', 'native_value'):
                    return ('Request/event duration localizes the symptom; it does not establish its underlying mechanism. '
                            'Measure the predicted operation cost, work per request, resource condition or other mechanistic quantity.')
                comparisons.append(comparison)
            if test.kind == 'qualitative' and (evidence.get('kind') != 'sample' or evidence.get('sample_type') != 'log'):
                return 'Qualitative causal tests need relevant log events. Timing-only trace examples cannot establish a quantitative mechanism.'
        if comparisons:
            for (a, b), (c, d) in zip(*(comparison_intervals(comp, self.sources) for comp in comparisons)):
                if (a == b or c == d) and not (a == b == c == d):
                    return 'Native point comparisons must use the same reference/comparison times for both explanations.'
                if a != b and c != d and min(b, d) <= max(a, c):
                    return 'The leading and alternative tests use disjoint periods; compare explanations over aligned windows.'
        return None
