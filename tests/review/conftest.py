"""tests/review: RED tests for docs/review/CODE-REVIEW.md findings.

Safety net: these tests must NEVER reach the real Docker daemon. Any
in-process attempt to spawn a binary named ``docker`` fails loudly. Tests that
run shell scripts put a recording ``docker`` shim first on PATH instead.
"""

import os
import pathlib
import subprocess
import sys

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def _is_docker(args):
    if isinstance(args, (list, tuple)) and args:
        first = args[0]
    elif isinstance(args, (str, bytes)):
        first = args.split()[0] if args.split() else ""
    else:
        return False
    if isinstance(first, bytes):
        first = first.decode("utf-8", "replace")
    return os.path.basename(str(first)) == "docker"


@pytest.fixture(autouse=True)
def _no_real_docker(monkeypatch):
    real_popen = subprocess.Popen

    class _GuardedPopen(real_popen):
        def __init__(self, args, *a, **kw):
            if _is_docker(args):
                raise RuntimeError("tests/review: real docker spawn blocked: %r" % (args,))
            super().__init__(args, *a, **kw)

    monkeypatch.setattr(subprocess, "Popen", _GuardedPopen)
    yield
