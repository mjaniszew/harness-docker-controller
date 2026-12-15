"""Shared test setup.

Task 08 (RV-19): the suite must be hermetic. A test may NEVER spawn a real
``docker`` process (that would mutate the developer's real engine), unless it
is explicitly marked ``integration`` or ``e2e``. The autouse guard below makes
any such spawn fail loudly with "real docker spawn in unit test".
"""

import os
import pathlib
import subprocess
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

_ALLOW_MARKERS = ("integration", "e2e")


def pytest_configure(config):
    config.addinivalue_line("markers", "integration: may call the real docker engine (opt-in)")
    config.addinivalue_line("markers", "e2e: may call the real docker engine (opt-in)")


def _argv0(args):
    if isinstance(args, (list, tuple)) and args:
        first = args[0]
    elif isinstance(args, (str, bytes)):
        parts = args.split()
        first = parts[0] if parts else ""
    else:
        return ""
    if isinstance(first, bytes):
        first = first.decode("utf-8", "replace")
    return os.path.basename(str(first))


@pytest.fixture(autouse=True)
def _no_real_docker(request, monkeypatch):
    if any(request.node.get_closest_marker(m) for m in _ALLOW_MARKERS):
        yield
        return
    real_popen = subprocess.Popen

    class _GuardedPopen(real_popen):
        def __init__(self, args, *a, **kw):
            if _argv0(args) == "docker":
                raise RuntimeError("real docker spawn in unit test: %r" % (args,))
            super().__init__(args, *a, **kw)

    monkeypatch.setattr(subprocess, "Popen", _GuardedPopen)
    yield
