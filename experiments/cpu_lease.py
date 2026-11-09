"""Bound the lifetime of a local CPU-budget experiment if its runner exits."""

import json
from pathlib import Path
import sys
import time

from faults import Docker, Fault, write_json


def expire(journal):
    while True:
        state = json.loads(journal.read_text())
        if state.get('cleanup_complete'):
            return
        remaining = state['expires_unix'] - time.time()
        if remaining <= 0:
            docker = Docker(Path(__file__).resolve().parents[1] / 'hotel-reservation', state['project'])
            Fault(docker, journal).restore()
            return
        time.sleep(min(1, remaining))


if __name__ == '__main__':
    journal = Path(sys.argv[1])
    try:
        expire(journal)
    except Exception as error:
        state = json.loads(journal.read_text())
        state['lease_error'] = str(error)
        write_json(journal, state)
        raise
