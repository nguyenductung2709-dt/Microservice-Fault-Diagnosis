import json
from pathlib import Path
import tempfile
import unittest

from evaluate import score, baseline_agent
from agent import source_snapshot
from report import Claim, Diagnosis


class EvaluationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / 'case/control').mkdir(parents=True)
        (self.root / 'output').mkdir()
        (self.root / 'case/control/ground_truth.json').write_text(json.dumps({'scenario': 'profile-cache-churn'}))
        (self.root / 'output/metadata.json').write_text(json.dumps({'status': 'completed', 'usage': [], 'queries': {}}))
        (self.root / 'output/diagnosis.json').write_text(json.dumps({'classification': 'degraded', 'claims': [{'text': 'Slow'}]}))
        self.run_info = dict(id='one', case=str(self.root / 'case'), output=str(self.root / 'output'), mode='structured')

    def test_incident_detection_does_not_imply_mechanism_or_claims_passed(self):
        result = score(self.run_info)
        self.assertTrue(result['incident_correct'])
        self.assertIsNone(result['mechanism_correct'])
        self.assertIsNone(result['localization_correct'])
        self.assertIsNone(result['unsupported_claim_indices'])
        reviewed = score(self.run_info, {'one': {'mechanism_correct': False, 'unsupported_claim_indices': [0]}})
        self.assertFalse(reviewed['mechanism_correct'])
        self.assertEqual(reviewed['unsupported_claim_indices'], [0])

    def test_invalid_review_indices_are_rejected(self):
        with self.assertRaises(ValueError):
            score(self.run_info, {'one': {'unsupported_claim_indices': [2]}})

    def test_failed_run_cannot_be_counted_as_correct(self):
        (self.root / 'output/diagnosis.json').unlink()
        result = score(self.run_info)
        self.assertFalse(result['incident_correct'])

    def test_hypothesis_or_error_queries_cannot_establish_observations(self):
        report = Diagnosis(classification='inconclusive', summary='Unknown', mechanism='', confidence='low',
                           affected_requests=[], claims=[Claim(kind='observation', text='A slow call', query_ids=['query:1'])],
                           alternatives=[], limitations=[])
        for status, tool in (('error', 'query_metrics'), ('ok', 'record_hypothesis')):
            with self.subTest(status=status, tool=tool), self.assertRaises(ValueError):
                report.validate_sources({'query:1': {'status': status, 'tool': tool}})
        report.claims[0].kind = 'limitation'
        report.validate_sources({'query:1': {'status': 'error', 'tool': 'query_metrics'}})


    def test_correct_localization_does_not_imply_correct_mechanism(self):
        result = score(self.run_info, {'one': {'localization_correct': True, 'mechanism_correct': False}})
        self.assertTrue(result['incident_correct'])
        self.assertTrue(result['localization_correct'])
        self.assertFalse(result['mechanism_correct'])

    def test_workload_control_uses_declared_healthy_expectation(self):
        (self.root/'case/control/ground_truth.json').write_text(json.dumps({'scenario':'workload-mix','expected_classification':'healthy'}))
        (self.root/'output/diagnosis.json').write_text(json.dumps({'classification':'healthy','claims':[]}))
        result=score(self.run_info)
        self.assertEqual(result['expected_classification'],'healthy')
        self.assertTrue(result['incident_correct'])


    def test_frozen_source_snapshot_excludes_credentials_and_test_fixtures(self):
        snapshot=source_snapshot()
        self.assertIn('agent.py',snapshot['files'])
        self.assertIn('report.py',snapshot['files'])
        self.assertNotIn('.env',snapshot['files'])
        self.assertFalse(any(name.startswith('test_') for name in snapshot['files']))
        self.assertEqual(snapshot['sha256'],source_snapshot()['sha256'])

    def test_committed_baseline_is_loaded_without_switching_working_tree(self):
        checkout=self.root/'baseline'
        commit,files=baseline_agent('HEAD',checkout)
        self.assertEqual(len(commit),40)
        self.assertTrue((checkout/'agent/agent.py').is_file())
        self.assertIn('agent/runtime.py',files)
        self.assertNotIn('.env',files)
