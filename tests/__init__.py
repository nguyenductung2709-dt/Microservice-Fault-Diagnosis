"""Test discovery for the repository's two standalone Python applications."""

from pathlib import Path
import sys


ROOT = Path(__file__).resolve().parents[1]
for application in ('agent', 'experiments'):
    sys.path.insert(0, str(ROOT / application))
