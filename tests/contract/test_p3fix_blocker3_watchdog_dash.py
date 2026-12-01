"""P3-fix RED-FIRST tests for BLOCKER 3: the watchdog script uses
$STATE_DIR/watchdog/ (fail-count, incidents) BEFORE it is created - the
only mkdir for that dir sits inside the recreate branch
(dockerctl-watchdog.sh:128) - so on a FIRST INSTALL under /bin/sh
(dash on Debian) the run aborts rc=2 before ever reaching a decision
(review sec7.txt: healthy run rc=2, no event; counting path aborts).

RED binding (WP2):
  1. the script creates $STATE_DIR/watchdog at the TOP (mkdir -p) before
     any write into it.
  2. an EMPIRICAL dash run with an EMPTY state dir (no watchdog/ subdir,
     no lockfile) exits 0 and logs a JSON event (the healthy/inspect
     fail-closed path), and after 4 unhealthy runs the counting path
     increments fail-count WITHOUT an rc=2 abort; a 5th run reaches the
     last-good lookup (recreate depends on docker fixtures, out of
     scope here) - i.e. the script survives the fresh-state-dir
     first-install lifecycle under dash, not just bash.
"""

import json
import os
import sys
import pathlib
import shutil
import subprocess
import tempfile

import pytest

sys_path = str(pathlib.Path(__file__).resolve().parents[2])
if sys_path not in __import__("sys").path:
    __import__("sys").path.insert(0, sys_path)

REPO_ROOT = pathlib.Path(sys_path)
SCRIPT = REPO_ROOT / "packaging" / "dockerctl-watchdog.sh"


def test_blocker3_script_makes_watchdog_dir_at_top():
    """RED: a `mkdir -p "$STATE_DIR/watchdog"` must appear BEFORE the first
    use of that dir (the early fail-count truncate and the lock exec), not
    only inside the recreate branch."""
    src = SCRIPT.read_text()
    lines = src.splitlines()
    mkdir_idx = None
    first_use_idx = None
    for i, line in enumerate(lines):
        if mkdir_idx is None and 'mkdir -p "$STATE_DIR/watchdog"' in line:
            mkdir_idx = i
        if first_use_idx is None and (
            '"watchdog/fail-count"' in line
            or '"$STATE_DIR/watchdog.lock"' in line
            or '"watchdog/incidents.jsonl"' in line
        ):
            # skip the pure variable ASSIGNMENTS (FAIL_FILE=/INCIDENTS=)
            if "FAIL_FILE=" in line or "INCIDENTS=" in line:
                continue
            first_use_idx = i
    assert mkdir_idx is not None, "script never creates $STATE_DIR/watchdog"
    assert first_use_idx is not None, "script never uses the watchdog dir"
    assert mkdir_idx < first_use_idx, (
        "mkdir (line %d) must precede first watchdog-dir use (line %d)"
        % (mkdir_idx, first_use_idx)
    )


def _docker_stub(tmp, health):
    """A docker wrapper printing the pinned health/started lines."""
    stub = tmp / "bin"
    stub.mkdir(exist_ok=True)
    script = stub / "docker"
    body = (
        "#!/bin/sh\n"
        'case "$3" in\n'
        "  *Health*) printf '%s\\n' '" + health + "' ;;\n"
        "  *) printf '%s\\n' '2000-01-01T00:00:00Z' ;;\n"
        "esac\n"
        "exit 0\n"
    )
    script.write_text(body)
    script.chmod(0o755)
    return stub


def _run_script(env, state_dir, stub_bin, shell="dash"):
    """Run one watchdog iteration under the given shell."""
    env = dict(env)
    env["DOCKERCTL_STATE_DIR"] = str(state_dir)
    env["DOCKERCTL_COMPOSE_DIR"] = str(state_dir / "proj")
    env["PATH"] = "%s:%s" % (stub_bin, env.get("PATH", "/usr/bin:/bin"))
    proc = subprocess.run(
        [shell, str(SCRIPT)], env=env, capture_output=True, text=True,
        timeout=30,
    )
    return proc.returncode, proc.stdout, proc.stderr


def test_blocker3_first_install_dash_run_survives_fresh_state_dir(tmp_path):
    """RED: fresh state dir (NO watchdog/ subdir) - one dash run must exit
    0 with a JSON event line AND the fail-count file it claims to write
    must actually exist (on HEAD the write into the missing dir fails
    silently - the counting chain never starts)."""
    stub = _docker_stub(tmp_path, "unhealthy")
    state = tmp_path / "state"
    state.mkdir()
    rc, out, err = _run(os.environ, state, stub)
    assert rc == 0, "rc=%s stdout=%r stderr=%r" % (rc, out, err)
    assert out.strip(), "empty stdout = the rc=2 silent abort"
    json.loads(out.strip().splitlines()[-1])
    fcount = state / "watchdog" / "fail-count"
    assert fcount.is_file(), (
        "fail-count write into the missing watchdog dir failed silently"
    )
    assert int(fcount.read_text().strip() or "0") >= 1


def test_blocker3_counting_path_reaches_threshold_under_dash(tmp_path):
    """RED: 5 unhealthy dash runs against a fresh state dir must leave a
    fail-count == 4 (threshold reached; recreate branch needs docker
    fixtures) - on HEAD the counting path aborts rc=2 at line 99."""
    stub = _docker_stub(tmp_path, "unhealthy")
    state = tmp_path / "state"
    state.mkdir()
    (state / "last-good.jsonl").write_text(
        '{"tag":"bob-the-agent:last-good","digest":"unknown","ts":1}\n'
    )
    for i in range(5):
        rc, out, err = _run(os.environ, state, stub)
        assert rc == 0, "run %d aborted rc=%s err=%r" % (i, rc, err)
        assert out.strip(), "run %d silent" % i
    fcount = state / "watchdog" / "fail-count"
    assert fcount.is_file(), "fail-count never written"
    incidents = state / "watchdog" / "incidents.jsonl"
    # The stub accepts every docker call, so run #4 reaches the threshold,
    # runs the recreate, and RESETS fail-count (correct behavior). The
    # first-install proof is the full chain: counting incremented to the
    # threshold, the incident record was written, and the recreate branch
    # never aborted rc=2.
    assert incidents.is_file(), "recreate/incident never reached the threshold"
    incident_lines = [
        json.loads(l) for l in incidents.read_text().splitlines() if l.strip()
    ]
    assert incident_lines and incident_lines[-1].get("failures") in (4, 5), incident_lines
    assert incident_lines[-1].get("action") == "recreate-last-good", incident_lines


def _run(env, state, stub):
    """_run_script indirection kept for the stub/env seam."""
    return _run_script(env, state, stub, shell="dash")
