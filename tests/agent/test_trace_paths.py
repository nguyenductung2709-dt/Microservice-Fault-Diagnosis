import io
import json
import unittest
import urllib.parse
from unittest.mock import patch

from incident import Incident
from monitoring import Monitoring
from evidence import Comparison

START, END = '1970-01-01T00:00:00Z', '1970-01-01T00:01:00Z'
WINDOWS = [dict(label='ref', start_utc=START, end_utc='1970-01-01T00:00:30Z'),
           dict(label='hit', start_utc='1970-01-01T00:00:30Z', end_utc=END)]


def trace(trace_id, start_us, extra_calls, inner_wait_us):
    """Entry span with N child calls of 1 ms; the child service spends inner_wait_us inside itself."""
    spans = [{'traceID': trace_id, 'spanID': 'root', 'operationName': 'GET /x', 'processID': 'p1',
              'startTime': start_us, 'duration': 20000 + inner_wait_us, 'references': []}]
    for index in range(1 + extra_calls):
        spans.append({'traceID': trace_id, 'spanID': f'c{index}', 'operationName': 'Call', 'processID': 'p2',
                      'startTime': start_us + 100, 'duration': 1000 + inner_wait_us,
                      'references': [{'refType': 'CHILD_OF', 'spanID': 'root'}]})
    return {'traceID': trace_id, 'spans': spans, 'processes': {'p1': {'serviceName': 'entry'}, 'p2': {'serviceName': 'worker'}}}


class TracePathTests(unittest.TestCase):
    def setUp(self):
        self.monitoring = Monitoring(Incident('Slower requests', START, END))

    def backend(self, request, timeout=None):
        query = urllib.parse.parse_qs(urllib.parse.urlparse(request.full_url).query)
        start = int(query['start'][0])
        affected = start >= 30_000_000
        data = [trace(f'{start:x}{i:02x}', start + i * 1000, 3 if affected else 0, 5000 if affected else 0) for i in range(int(query['limit'][0]))]
        return io.BytesIO(json.dumps({'data': data}).encode())

    def test_calls_per_trace_and_self_time_separate_more_calls_from_slower_inside(self):
        with patch('urllib.request.urlopen', side_effect=self.backend):
            result = self.monitoring.compare_trace_paths('entry', '', WINDOWS, 120)
        groups = {(g['labels']['span_service'], g['labels']['span_operation']): g['id'] for g in result.data['groups']}
        rows = {row['label']: row for row in result.data['windows']}
        worker = groups[('worker', 'Call')]
        self.assertEqual(rows[f'{worker}.ref']['calls_per_trace'], 1)
        self.assertEqual(rows[f'{worker}.hit']['calls_per_trace'], 4)
        self.assertAlmostEqual(rows[f'{worker}.hit']['self_ms'], 6.0)
        entry = groups[('entry', 'GET /x')]
        # Children overlap, so the entry's self time is its duration minus the union, not the sum.
        self.assertAlmostEqual(rows[f'{entry}.hit']['self_ms'], 25 - 6)
        self.assertTrue(rows[f'{worker}.hit']['adequate_coverage'])
        # Provenance stays compact: identifiers only.
        self.assertTrue(all(set(s['response']) == {'trace_ids'} for s in result.sources))

    def test_numerical_claims_can_cite_trace_path_windows(self):
        with patch('urllib.request.urlopen', side_effect=self.backend):
            result = self.monitoring.compare_trace_paths('entry', '', WINDOWS, 120)
        worker = next(g['id'] for g in result.data['groups'] if g['labels']['span_service'] == 'worker')
        source = {**result.data, 'status': 'ok', 'tool': 'compare_trace_paths'}
        claim = Comparison(query_id='query:1', field='calls_per_trace', baseline=f'{worker}.ref', compared=f'{worker}.hit', direction='increased')
        self.assertIsNone(claim.problem({'query:1': source}))

    def test_rejects_too_many_windows(self):
        with self.assertRaises(ValueError):
            self.monitoring.compare_trace_paths('entry', '', WINDOWS * 3, 120)


if __name__ == '__main__':
    unittest.main()
