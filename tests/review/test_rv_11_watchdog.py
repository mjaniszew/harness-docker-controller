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


UNIT = REPO_ROOT / "packaging" / "dockerctl-watchdog.service.template"
SCRIPT = REPO_ROOT / "packaging" / "dockerctl-watchdog.sh"


def _values(key):
    out = []
    for line in UNIT.read_text().splitlines():
        line = line.strip()
        if line.startswith(key + "="):
            out.extend(line.split("=", 1)[1].split())
    return out


def test_watchdog_unit_state_dir_is_writable():
    assert "/var/lib/dockerctl" in _values("ReadWritePaths"), UNIT.read_text()
    assert "/var/lib/dockerctl" not in _values("ReadOnlyPaths"), UNIT.read_text()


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


def _watchdog_env(tmp_path, images_present=True, threshold="1"):
    state = tmp_path / "state"
    state.mkdir(exist_ok=True)
    (state / "last-good.jsonl").write_text(
        '{"inflight": true}\n{"tag":"img:v1","digest":"sha256:d1","ts":1,"event":"update-done"}\n'
        '{"inflight": false}\n')
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    log = tmp_path / "docker.log"
    write_exe(bindir / "docker", "#!/bin/sh\necho \"$@\" >> '%s'\n"
              "case \"$*\" in *Health.Status*) echo unhealthy ;;"
              " *StartedAt*) echo 2020-01-01T00:00:00Z ;;"
              " \"image inspect\"*) exit %d ;; esac\nexit 0\n" % (log, 0 if images_present else 1))
    write_exe(bindir / "flock", "#!/bin/sh\nexit 0\n")
    env = dict(os.environ)
    env.update(PATH=str(bindir) + os.pathsep + env.get("PATH", ""), DOCKERCTL_STATE_DIR=str(state),
               DOCKERCTL_COMPOSE_DIR=str(tmp_path), DOCKERCTL_AGENT_SERVICE="harness",
               DOCKERCTL_AGENT_NAME="dctl-harness", DOCKERCTL_FAIL_THRESHOLD=threshold)
    return env, state, log


def test_sustained_unhealthy_recreates_configured_service(tmp_path):
    env, state, log = _watchdog_env(tmp_path)
    proc = subprocess.run(["sh", str(SCRIPT)], env=env, capture_output=True, text=True, timeout=30)
    calls = log.read_text().splitlines()
    ups = [c for c in calls if c.startswith("compose ")]
    assert ups and ups[-1].endswith("up -d --no-deps --force-recreate harness"), (calls, proc.stdout)
    assert any("dctl-harness" in c for c in calls if "inspect" in c), calls
    override = (state / "watchdog-override.yaml").read_text()
    assert "harness:" in override and "image: img:v1" in override, override
    assert '"event":"recreate"' in proc.stdout


def test_no_latest_fallback_when_last_good_image_is_gone(tmp_path):
    env, state, log = _watchdog_env(tmp_path, images_present=False)
    proc = subprocess.run(["sh", str(SCRIPT)], env=env, capture_output=True, text=True, timeout=30)
    calls = log.read_text().splitlines()
    assert not [c for c in calls if c.startswith("compose ")], calls
    assert "no_last_good_image" in proc.stdout and "latest" not in proc.stdout, proc.stdout
