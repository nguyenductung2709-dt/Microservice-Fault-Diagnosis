import unittest

from investigation_state import Assessment, InvestigationState


def intent(ids=None, assessments=None):
    return dict(question='Did the selected resource change?', hypothesis_ids=['H1'] if ids is None else ids,
                prediction='A rise supports local resource pressure; a stable value weakens it.', assessments=assessments or [])


def assess(ref='query:1', hypothesis='H1', outcome='supports'):
    return Assessment(query_id=ref, hypothesis_id=hypothesis, outcome=outcome, finding='The observed rate increased in the selected interval.')


class StateTests(unittest.TestCase):
    def setUp(self):
        self.hypotheses = {'H1': dict(supporting_queries=[], contradicting_queries=[]),
                           'H2': dict(supporting_queries=[], contradicting_queries=[])}
        self.state = InvestigationState(self.hypotheses)

    def measure(self, ref='query:1', ids=None, turn=1, status='ok'):
        plan = self.state.prepare_query(intent(ids), turn)
        self.state.measured(ref, plan, turn, status)

    def test_next_query_must_assess_prior_result_without_an_extra_turn(self):
        self.measure()
        with self.assertRaisesRegex(ValueError, 'Assess prior'):
            self.state.prepare_query(intent(), 2)
        plan = self.state.prepare_query(intent(assessments=[assess().model_dump()]), 2)
        self.state.measured('query:2', plan, 2, 'ok')
        self.assertEqual(self.hypotheses['H1']['supporting_queries'], ['query:1'])
        self.assertEqual([p['query_id'] for p in self.state.pending()], ['query:2'])

    def test_independent_same_turn_measurements_are_allowed(self):
        self.measure('query:1', ['H1'], turn=1)
        self.measure('query:2', ['H2'], turn=1)
        self.assertEqual(len(self.state.pending()), 2)
        self.assertEqual(self.state.pending(before_turn=1), [])

    def test_unassessed_other_hypothesis_does_not_block_independent_work(self):
        self.measure('query:1',['H2'],turn=1)
        self.state.prepare_query(intent(ids=['H1']),2)
        self.assertEqual(self.state.pending()[0]['hypothesis_ids'],['H2'])

    def test_catalogs_are_context_without_an_assessment_backlog(self):
        plan = self.state.prepare_query(intent(ids=['H1','H2']),1)
        self.state.measured('query:1',plan,1,'ok',result={'status':'ok','evidence':{'kind':'discovery','fields':{}}})
        self.assertEqual(self.state.pending(),[])
        self.assertEqual(len(self.state.history),2)
        self.assertTrue(all(a['outcome']=='inconclusive' for a in self.state.history))

    def test_triage_can_inform_later_hypotheses_without_becoming_a_prediction_test(self):
        state = InvestigationState({})
        triage = state.prepare_query(intent(ids=[]), 1)
        state.measured('query:1', triage, 1, 'ok')
        state.hypotheses['H1'] = dict(supporting_queries=[], contradicting_queries=[])
        state.apply_assessments([assess()])
        self.assertEqual(state.pending(), [])
        self.assertEqual(state.history[0]['basis'], 'triage_interpretation')
        self.assertEqual(state.hypotheses['H1']['supporting_queries'], ['query:1'])

    def test_failed_measurement_cannot_support_or_reject_a_cause(self):
        self.measure(status='error')
        for outcome in ('supports', 'contradicts'):
            with self.assertRaisesRegex(ValueError, 'inconclusive'):
                self.state.apply_assessments([assess(outcome=outcome)])
        self.state.apply_assessments([assess(outcome='inconclusive')])
        self.assertEqual(self.state.pending(), [])
        self.assertEqual(self.hypotheses['H1']['inconclusive_queries'], ['query:1'])

    def test_unknown_or_unrelated_evidence_cannot_change_the_ledger(self):
        self.measure()
        for a in (assess(ref='query:99'), assess(hypothesis='H2')):
            with self.assertRaises(ValueError):
                self.state.apply_assessments([a])
        self.assertEqual(self.state.assessments, {})
        self.assertEqual(self.hypotheses['H1']['supporting_queries'], [])

    def test_invalid_batch_is_atomic_and_repeat_assessment_is_idempotent(self):
        self.measure()
        with self.assertRaises(ValueError):
            self.state.apply_assessments([assess(), assess(ref='unknown')])
        self.assertEqual(self.state.assessments, {})
        self.state.apply_assessments([assess()])
        self.state.apply_assessments([assess()])
        self.assertEqual(len(self.state.history), 1)
