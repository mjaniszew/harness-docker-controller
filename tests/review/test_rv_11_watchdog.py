"""RV-11: the watchdog is inoperative.

Correct behaviour: the unit gives the script a writable state dir, and only
the LAST ``inflight`` record decides the in-flight skip. The script runs
under ``sh`` with PATH shims (recording ``docker``/``flock``); no real
Docker is touched.
"""

import os
import subprocess

import pytest

from _rv_helpers import REPO_ROOT, write_exe

XF = pytest.mark.xfail(
    strict=True,
    reason="RV-11: watchdog read-only state dir / sticky inflight -> docs/tasks/05-packaging-install-watchdog.md",
)

UNIT = REPO_ROOT / "packaging" / "dockerctl-watchdog.service.template"
SCRIPT = REPO_ROOT / "packaging" / "dockerctl-watchdog.sh"


def _values(key):
    out = []
    for line in UNIT.read_text().splitlines():
        line = line.strip()
        if line.startswith(key + "="):
            out.extend(line.split("=", 1)[1].split())
    return out


@XF
def test_watchdog_unit_state_dir_is_writable():
    assert "/var/lib/dockerctl" in _values("ReadWritePaths"), UNIT.read_text()
    assert "/var/lib/dockerctl" not in _values("ReadOnlyPaths"), UNIT.read_text()


@XF
def test_cleared_inflight_does_not_skip_forever(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    (state / "last-good.jsonl").write_text(
        '{"tag":"bob-the-agent:v1","digest":"sha256:x","inflight": true}\n'
        '{"inflight": false}\n'
    )
    bindir = tmp_path / "bin"
    bindir.mkdir()
    log = tmp_path / "docker.log"
    write_exe(bindir / "docker", "#!/bin/sh\necho \"$@\" >> '%s'\n"
              "case \"$*\" in *Health.Status*) echo unhealthy ;;"
              " *StartedAt*) echo 2020-01-01T00:00:00Z ;; esac\nexit 0\n" % log)
    write_exe(bindir / "flock", "#!/bin/sh\nexit 0\n")
    env = dict(os.environ)
    env.update(PATH=str(bindir) + os.pathsep + env.get("PATH", ""),
               DOCKERCTL_STATE_DIR=str(state), DOCKERCTL_COMPOSE_DIR=str(tmp_path))
    proc = subprocess.run(["sh", str(SCRIPT)], env=env, capture_output=True, text=True,
                          timeout=30)
    assert "skip_inflight" not in proc.stdout, proc.stdout
