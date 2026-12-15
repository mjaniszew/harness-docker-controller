"""tests/review: RED tests for docs/review/CODE-REVIEW.md findings.

Safety net: these tests must NEVER reach the real Docker daemon. The
autouse spawn guard lives in tests/conftest.py (task 08) and applies here
too. Tests that run shell scripts put a recording ``docker`` shim first on
PATH instead.
"""

import pathlib
import sys


REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
