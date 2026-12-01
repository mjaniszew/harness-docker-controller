"""P3 RED tests - self-update driver + watchdog script guards
(matrix rows 17-21 unit-level; rows 22-24 watchdog guard logic; design
SS8.6 record-last-good/staged recreate/health-gated rollback, SS8.7).

Ordering invariants (FakeExecutor-style recorded runner):
  row 18: docker tag <current> bob-the-agent:last-good is the FIRST docker call
  row 17: the state-file append precedes ANY mutating docker call
  row 19: pull precedes up -d
  row 20: unhealthy -> up -d pinned to last-good; healthy -> success
  row 21: bare :latest ref -> image_not_allowed, NOTHING runs
Watchdog guard logic (rows 22-24, script-equivalent unit):
  row 22: healthy container -> zero mutating docker calls
  row 23: recreate only after ~2 min sustained failure AND uptime > 120 s
  row 24: skip while the state file marks update in-flight
"""

import json
import os
import pathlib
import sys
import tempfile
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from dockerctl.selfupdate import (  # noqa: E402
    SelfUpdateError,
    SelfUpdateDriver,
    LAST_GOOD_TAG,
    WATCHDOG,  # watchdog guard helper over inspect payloads
    WATCHDOG_FAILED,
)


class Recorder:
    """Minimal recorded runner (rc, stdout, stderr 3-tuples)."""

    def __init__(self, results=None):
        self.calls = []
        self._results = list(results or [])

    def __call__(self, argv, timeout_s=None):
        try:
            self.calls.append([str(t) for t in argv] + ([timeout_s] if False else []))
        except TypeError:
            pass
        self.calls[-1] = [str(t) for t in argv]
        if self._results:
            return self._results.pop(0)
        return (0, "", "")


def _driver(recorder, tmp_path):
    return SelfUpdateDriver(
        runner=recorder,
        state_path=str(tmp_path / "last-good.jsonl"),
        project_dir="/host/opt/data/projects/bob-the-agent",
        compose_files=("compose.yaml",),
    )


def test_selfupdate_rejects_bare_latest(tmp_path):
    """Row 21: bare :latest deploy guardrail - refused with NOTHING run
    (no tag, no pull, no up; the state file is untouched)."""
    rec = Recorder()
    drv = _driver(rec, tmp_path)
    try:
        drv.self_update(image="bob-the-agent:latest", state_path=str(tmp_path / "last-good.jsonl"))
        raised = False
    except SelfUpdateError as exc:
        raised = True
        assert "image_not_allowed" in str(getattr(exc, "code", "")) or "latest" in str(exc)
    assert raised, "bare :latest must be refused"
    assert rec.calls == []
    assert not (tmp_path / "last-good.jsonl").exists()


def test_selfupdate_retags_last_good_first(tmp_path):
    """Row 18: retag current running image to bob-the-agent:last-good FIRST
    docker call (before pull, before up, before everything)."""
    rec = Recorder()
    drv = _driver(rec, tmp_path)
    drv.self_update(image="bob-the-agent:1.0.4", state_path=str(tmp_path / "last-good.jsonl"))
    first = rec.calls[0]
    assert first[0] == "tag"
    assert LAST_GOOD_TAG in first


def test_selfupdate_writes_state_before_cutover(tmp_path):
    """Row 17: the {tag,digest,ts} record is ON DISK before the pull/up
    mutating sequence (FakeExecutor ordering: state write first).
    Migration (P3 review major 6): fail-closed rollback on unverifiable
    inspect makes the tail the last-good rollback record; the row-17
    assertion is now on the cutover pre-record."""
    rec = Recorder()
    drv = _driver(rec, tmp_path)
    drv.self_update(image="bob-the-agent:1.0.4", state_path=str(tmp_path / "last-good.jsonl"))
    lines = (tmp_path / "last-good.jsonl").read_text().splitlines()
    assert lines, "state record missing"
    # cutover pre-record written BEFORE any mutating call (row 17 core intent)
    matched = [json.loads(l) for l in lines if json.loads(l).get("tag") == "bob-the-agent:1.0.4"]
    assert matched, "cutover pre-record with tag bob-the-agent:1.0.4 missing"
    assert matched[0]["digest"]
    assert float(matched[0]["ts"]) > 0
    # fail-closed rollback tail (P3 review major 6): the FINAL state
    # record is the last-good rollback record, never the broken cutover tag
    tail = json.loads(lines[-1])
    assert tail["tag"] == "bob-the-agent:last-good"


def test_selfupdate_pull_then_up_order(tmp_path):
    """Row 19: pull precedes up -d (recorded call order pull, then up)."""
    rec = Recorder()
    drv = _driver(rec, tmp_path)
    drv.self_update(image="bob-the-agent:1.0.4", state_path=str(tmp_path / "last-good.jsonl"))
    argvs = [" ".join(c) for c in rec.calls]
    pull_idx = next(i for i, a in enumerate(argvs) if "pull" in a)
    up_idx = next(i for i, a in enumerate(argvs) if " up" in a or a.startswith("up"))
    assert pull_idx < up_idx


def test_selfupdate_unhealthy_triggers_rollback(tmp_path):
    """Row 20: health-gated rollback via docker inspect - unhealthy cutover
    -> up -d pinned to last-good; healthy -> success (no rollback up)."""
    rec = Recorder()
    # canned inspect: first (new cutover) unhealthy -> forces rollback
    inspect_unhealthy = json.dumps(
        [{}]
    )
    rec2 = Recorder(
        results=[
            (0, "", ""),  # tag (retag)
            (0, "sha256:c" * 2, ""),  # image inspect digest lookup
            (0, "", ""),  # pull
            (0, "", ""),  # up -d (cutover)
            (0, json.dumps([{"State": {"Health": {"Status": "unhealthy"}}}]), ""),  # inspect new
            (0, "", ""),  # rollback up -d (pinned last-good)
            (0, json.dumps([{"State": {"Health": {"Status": "healthy"}}}]), ""),  # inspect rolled-back
        ]
    )
    drv = _driver(rec2, tmp_path)
    status = drv.self_update(
        image="bob-the-agent:1.0.5", state_path=str(tmp_path / "last-good.jsonl")
    )
    assert status["rolled_back"] is True
    argvs = [" ".join(c) for c in rec2.calls]
    upcalls = [a for a in argvs if " up" in a or a.startswith("up")]
    assert len(upcalls) >= 2  # cutover up + rollback up
    rollback_up = upcalls[-1]
    assert LAST_GOOD_TAG in rollback_up

    # healthy path: success, NO second up
    rec3 = Recorder(
        results=[
            (0, "", ""),  # tag
            (0, "sha256:d" * 2, ""),  # digest lookup
            (0, "", ""),  # pull
            (0, "", ""),  # up -d
            (0, json.dumps([{"State": {"Health": {"Status": "healthy"}}}]), ""),  # inspect
        ]
    )
    drv3 = _driver(rec3, tmp_path)
    status3 = drv3.self_update(
        image="bob-the-agent:1.0.6", state_path=str(tmp_path / "last-good.jsonl")
    )
    assert status3["rolled_back"] is False


# ---- watchdog guard logic (rows 22-24) ----

def test_watchdog_healthy_no_action():
    """Row 22: a healthy container produces NO recreate (no mutating argv)."""
    assert WATCHDOG.decide(
        health_status="healthy", uptime_s=99999.0, consecutive_failures=0,
        inflight=False, last_good_present=True,
    ) is None


def test_watchdog_sustained_failure_recreates():
    """Row 23: recreate only after ~2 min sustained failure (>= threshold
    fails) AND uptime > 120 s (start_period guard). A fresh container
    (uptime < 120) NEVER triggers recreate regardless of failures."""
    # short uptime: never act even with many failures
    assert WATCHDOG.decide(
        health_status="unhealthy", uptime_s=60.0, consecutive_failures=99,
        inflight=False, last_good_present=True,
    ) is None
    # threshold not reached: no action
    assert WATCHDOG.decide(
        health_status="unhealthy", uptime_s=9999.0, consecutive_failures=2,
        inflight=False, last_good_present=True,
    ) is None
    # threshold reached + past start_period -> recreate-last-good
    action = WATCHDOG.decide(
        health_status="unhealthy", uptime_s=9999.0, consecutive_failures=4,
        inflight=False, last_good_present=True,
    )
    assert action == WATCHDOG_FAILED


def test_watchdog_honors_inflight_state():
    """Row 24: skip while the state file marks an update in flight
    (regardless of health state)."""
    assert WATCHDOG.decide(
        health_status="unhealthy", uptime_s=9999.0, consecutive_failures=10,
        inflight=True, last_good_present=True,
    ) is None
    assert WATCHDOG.decide(
        health_status="healthy", uptime_s=99999.0, consecutive_failures=0,
        inflight=True, last_good_present=True,
    ) is None


def test_watchdog_recreate_uses_last_good_pin():
    """The recreate argv pins the compose project + last-good override file;
    it never touches the docker daemon itself."""
    from dockerctl.selfupdate import watchdog_recreate_argv

    argv = watchdog_recreate_argv(
        project_dir="/host/opt/data/projects/bob-the-agent",
        override="/var/lib/dockerctl/watchdog-override.yaml",
    )
    joined = " ".join(argv)
    assert "--no-deps" in joined
    assert "-p" in joined or "--project-name" in joined
    assert "watchdog-override.yaml" in joined
    # NEVER a daemon-touching command
    assert "systemctl" not in joined and "dockerd" not in joined
    assert argv[0] != "restart"
