"""RV-19: unit tests spawn a real ``docker compose up -d``.

Correct behaviour: the unit tests that exercise real-mode compose inject a
stub supervisor, so running them never executes ``docker``. Checked by
running those files in a child pytest with a recording ``docker`` shim first
on PATH (the shim only records; the real daemon is never reached).
"""

import os
import subprocess
import sys

import pytest

from _rv_helpers import REPO_ROOT, write_exe

XF = pytest.mark.xfail(
    strict=True,
    reason="RV-19: unit tests spawn real docker compose -> docs/tasks/08-test-hygiene-and-cleanup.md",
)

FILES = ["tests/unit/test_p3fix_M8_yaml_failclosed.py",
         "tests/unit/test_p3fix_blocker1_argv.py"]


@XF
def test_unit_suite_never_spawns_docker(tmp_path):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    log = tmp_path / "docker.log"
    log.write_text("")
    write_exe(bindir / "docker", "#!/bin/sh\necho \"docker $*\" >> '%s'\nexit 0\n" % log)
    env = dict(os.environ)
    env["PATH"] = str(bindir) + os.pathsep + env.get("PATH", "")
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    proc = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
                           *FILES], cwd=str(REPO_ROOT), env=env, capture_output=True,
                          text=True, timeout=300)
    spawned = [ln for ln in log.read_text().splitlines() if ln.strip()]
    assert spawned == [], "unit tests spawned docker %d times, e.g. %r\n%s" % (
        len(spawned), spawned[:1], proc.stdout[-500:])
