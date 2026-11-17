import json
import gzip
import hashlib
from pathlib import Path
import tempfile
import unittest

from evaluate import score, baseline_agent, snapshot_agent, split_of, collection_of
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

    def test_test_collections_form_one_test_set(self):
        self.assertEqual([split_of({'split': s, 'scenario': 'x'}) for s in ('test', 'test-v2', 'test-v3', 'dev')],
                         ['test', 'test', 'test', 'dev'])
        self.assertEqual([collection_of({'split': s, 'scenario': 'x'}) for s in ('test', 'test-v2', 'test-v3', 'dev')],
                         [1, 2, 3, None])

    def test_invalid_review_indices_are_rejected(self):
        with self.assertRaises(ValueError):
            score(self.run_info, {'one': {'unsupported_claim_indices': [2]}})

    def test_failed_run_cannot_be_counted_as_correct(self):
        (self.root / 'output/diagnosis.json').unlink()
        result = score(self.run_info)
        self.assertFalse(result['incident_correct'])

    def test_validation_audit_disqualifies_case_without_rewriting_original_validation(self):
        path = self.root / 'case/control/ground_truth.json'
        original = {'scenario': 'profile-cache-churn', 'validation': {'passed': True}}
        path.write_text(json.dumps(original))
        audit = self.root / 'case/control/validation-audit.json'
        audit.write_text(json.dumps({'passed': False, 'reason': 'Control has a tail regression'}))
        result = score(self.run_info)
        self.assertFalse(result['experiment_validation_passed'])
        self.assertTrue(result['original_validation_passed'])
        self.assertEqual(json.loads(path.read_text()), original)
        original['validation']['passed'] = False
        path.write_text(json.dumps(original))
        audit.write_text(json.dumps({'passed': True}))
        self.assertFalse(score(self.run_info)['experiment_validation_passed'])

    def test_error_queries_cannot_establish_observations(self):
        report = Diagnosis(classification='inconclusive', summary='Unknown', mechanism='', confidence='low',
                           affected_requests=[], claims=[Claim(kind='observation', text='A slow call', query_ids=['query:1'])],
                           alternatives=[], limitations=[])
        with self.assertRaises(ValueError):
            report.validate_sources({'query:1': {'status': 'error', 'tool': 'query_metrics'}})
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

    def test_saved_snapshot_replays_exact_sources_and_rejects_tampering_or_paths(self):
        snapshot = source_snapshot()
        path = self.root / 'frozen-agent.json.gz'
        def save(value):
            with gzip.open(path, 'wt') as handle:
                json.dump(value, handle)
        save(snapshot)
        digest, files = snapshot_agent(path, self.root / 'replay')
        self.assertEqual(digest, snapshot['sha256'])
        self.assertEqual((self.root / 'replay/agent/runtime.py').read_text(), snapshot['files']['runtime.py'])
        self.assertNotIn('.env', files)
        snapshot['files']['agent.py'] += '\n# tampered'
        save(snapshot)
        with self.assertRaisesRegex(ValueError, 'SHA256'):
            snapshot_agent(path, self.root / 'invalid')
        snapshot['files']['../outside.py'] = 'invalid'
        snapshot['sha256'] = hashlib.sha256(json.dumps(snapshot['files'], sort_keys=True, separators=(',', ':')).encode()).hexdigest()
        save(snapshot)
        with self.assertRaisesRegex(ValueError, 'flat'):
            snapshot_agent(path, self.root / 'invalid')
        self.assertFalse((self.root / 'invalid').exists())
