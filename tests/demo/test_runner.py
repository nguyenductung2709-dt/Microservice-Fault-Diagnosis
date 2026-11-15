import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'demo'))
import runner


class ProgressTests(unittest.TestCase):
    def test_turn_and_query_lines_become_events(self):
        self.assertEqual(runner.parse_progress('Investigation 3/12'), {'type': 'turn', 'turn': 3, 'total': 12})
        args = json.dumps({'query': 'rate(x[1m])', 'start_utc': 'a b'})
        event = runner.parse_progress(f'query:4 query_metrics {args} {json.dumps({"status": "error", "error": "bad"})}')
        self.assertEqual((event['id'], event['tool'], event['arguments']['query'], event['status']),
                         ('query:4', 'query_metrics', 'rate(x[1m])', 'error'))
        self.assertIsNone(runner.parse_progress('unrelated output'))

    def test_malformed_query_line_degrades_to_text_arguments(self):
        event = runner.parse_progress('query:1 find_traces not-json')
        self.assertEqual((event['tool'], event['status']), ('find_traces', None))


class CaseTests(unittest.TestCase):
    def test_only_validated_unsuperseded_cases_are_offered(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name, passed, audit in (('good', True, None), ('failed', False, None), ('superseded', True, False)):
                case = root / 'heldout-v1/standard' / name
                (case / 'agent_input').mkdir(parents=True)
                (case / 'control').mkdir()
                (case / 'agent_input/incident.json').write_text(json.dumps({'symptom': 's', 'start_utc': 'a', 'end_utc': 'b'}))
                (case / 'control/ground_truth.json').write_text(json.dumps({'scenario': name, 'validation': {'passed': passed}}))
                if audit is not None:
                    (case / 'control/validation-audit.json').write_text(json.dumps({'passed': audit}))
            original, runner.ARTIFACTS = runner.ARTIFACTS, root
            try:
                self.assertEqual([c['case'].name for c in runner.recorded_cases()], ['good'])
            finally:
                runner.ARTIFACTS = original


if __name__ == '__main__':
    unittest.main()
