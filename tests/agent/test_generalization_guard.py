"""Guard against encoding the testbed or its faults in model-visible text.

Instructions, tool descriptions and report fields must teach general
investigation, usable on any microservice system. The agent discovers this
system's services, fields and dependencies through its tools at run time.
"""

import json
from pathlib import Path
import re
import unittest

from agent import INSTRUCTIONS
from monitoring import TOOLS
from report import Diagnosis

ROOT = Path(__file__).resolve().parents[2]

# Testbed-specific names: services, data stores, routes, log fields, scenarios and fault settings.
FORBIDDEN = [
    r'\bprofile\b', r'\bgeo\b', r'\breservation\b', r'\brecommendation\b', r'\battractions\b', r'\bsearch service\b',
    r'\brate service\b', r'\breview service\b', r'\buser service\b', r'\bfrontend\b',
    r'memcache', r'mongo', r'\bconsul\b', r'/hotels', r'/restaurants', r'\bhotels?\b', r'\brestaurants?\b',
    r'http_route', r'parent_rpc', r'dependency_operation', r'cgroup_', r'_seconds_total',
    r'cache[ -]churn', r'workload[ -]mix', r'decoy', r'db[ -]latency', r'lock[ -]contention', r'\blocks?\b', r'critical section', r'duplicat', r'retr(y|ies)', r'\b(20|40|60|200) ?ms\b',
]


def model_visible_text():
    runtime = (ROOT / 'agent/runtime.py').read_text()
    # String literals the runtime injects into model input (turn budget, repair feedback).
    injected = ' '.join(re.findall(r"'([^'\n]{20,})'", runtime))
    return {'instructions': INSTRUCTIONS, 'tools': json.dumps(TOOLS),
            'report schema': json.dumps(Diagnosis.model_json_schema()), 'runtime messages': injected}


class GeneralizationGuardTests(unittest.TestCase):
    def test_model_visible_text_names_no_testbed_service_field_or_fault(self):
        problems = []
        for source, text in model_visible_text().items():
            for pattern in FORBIDDEN:
                for match in re.finditer(pattern, text, re.IGNORECASE):
                    context = text[max(0, match.start() - 60):match.end() + 60].replace('\n', ' ')
                    problems.append(f'{source}: {match.group(0)!r} in ...{context}...')
        self.assertEqual(problems, [], '\n'.join(problems))


if __name__ == '__main__':
    unittest.main()
