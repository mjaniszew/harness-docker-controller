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


# Task 03 (RV-12, intentional rewrite): the protocol now reads the RUNNING
# image first, tags IT as <repo>:last-good, pulls only when the new image is
# missing, recreates only the agent service and POLLS health. The rows below
# keep their original intent on the fixed protocol.
class ScriptRunner:
    """Task 03: verb-scripted runner for the fixed SelfUpdateDriver protocol
    (running image via inspect -f Config.Image, health via inspect -f
    State.Health; compose argv carries no leading 'docker')."""

    def __init__(self, running="bob-the-agent:1.0.3", health=("healthy",), up_rc=(0,),
                 new_present=False):
        self.calls = []
        self.running = running
        self.health = list(health)
        self.up_rc = list(up_rc)
        self.new_present = new_present

    def __call__(self, argv, timeout_s=None):
        argv = [str(t) for t in argv]
        self.calls.append(argv)
        if argv[:1] == ["inspect"] and "{{.Config.Image}}" in argv:
            return (0, self.running + "\n", "")
        if argv[:1] == ["inspect"]:
            status = self.health.pop(0) if len(self.health) > 1 else self.health[0]
            return (0, status + "\n", "")
        if argv[:2] == ["image", "inspect"]:
            if argv[-1] == self.running or self.new_present:
                return (0, "sha256:digest\n", "")
            return (1, "", "No such image")
        if argv[:1] == ["compose"]:
            rc = self.up_rc.pop(0) if len(self.up_rc) > 1 else self.up_rc[0]
            return (rc, "", "" if rc == 0 else "compose failed")
        return (0, "", "")


def _sdriver(runner, tmp_path, **kw):
    return SelfUpdateDriver(runner=runner, state_path=str(tmp_path / "last-good.jsonl"),
                            project_dir="/host/opt/data/projects/bob-the-agent",
                            compose_files=("compose.yaml",), sleep=lambda s: None, **kw)


def test_selfupdate_retags_last_good_first(tmp_path):
    """Row 18: the first MUTATING call retags the RUNNING image as last-good."""
    r = ScriptRunner()
    _sdriver(r, tmp_path).self_update(image="bob-the-agent:1.0.4")
    mutating = [c for c in r.calls if c[:1] != ["inspect"] and c[:2] != ["image", "inspect"]]
    assert mutating[0] == ["tag", "bob-the-agent:1.0.3", LAST_GOOD_TAG], r.calls


def test_selfupdate_writes_state_before_cutover(tmp_path):
    """Row 17: the {tag,digest,ts} record of the running image is on disk
    before the cutover; the in-flight marker is set then cleared."""
    r = ScriptRunner()
    seen = []
    orig = r.__call__

    def spy(argv, timeout_s=None):
        if argv[:1] == ["compose"]:
            seen.append((tmp_path / "last-good.jsonl").read_text())
        return orig(argv, timeout_s)

    _sdriver(spy, tmp_path).self_update(image="bob-the-agent:1.0.4")
    assert seen and '"tag":"bob-the-agent:1.0.3"' in seen[0] and '"inflight":true' in seen[0]
    tail = [json.loads(l) for l in (tmp_path / "last-good.jsonl").read_text().splitlines()]
    assert tail[-1] == {"inflight": False, "ts": tail[-1]["ts"]}


def test_selfupdate_pull_then_up_order(tmp_path):
    """Row 19: when the new image is missing locally, pull precedes up."""
    r = ScriptRunner(new_present=False)
    _sdriver(r, tmp_path).self_update(image="bob-the-agent:1.0.4")
    verbs = [c[0] for c in r.calls]
    assert verbs.index("pull") < next(i for i, c in enumerate(r.calls) if c[:1] == ["compose"])
    r2 = ScriptRunner(new_present=True)
    _sdriver(r2, tmp_path).self_update(image="bob-the-agent:1.0.4")
    assert "pull" not in [c[0] for c in r2.calls]


def test_selfupdate_unhealthy_triggers_rollback(tmp_path):
    """Row 20: unhealthy cutover -> up pinned to last-good; healthy -> no
    second up."""
    r = ScriptRunner(health=("unhealthy", "healthy"))
    status = _sdriver(r, tmp_path).self_update(image="bob-the-agent:1.0.5")
    assert status["rolled_back"] is True
    ups = [c for c in r.calls if c[:1] == ["compose"]]
    assert len(ups) == 2
    assert "image: %s" % LAST_GOOD_TAG in open(ups[-1][ups[-1].index("up") - 1]).read()
    r3 = ScriptRunner(health=("starting", "healthy"))
    status3 = _sdriver(r3, tmp_path).self_update(image="bob-the-agent:1.0.6")
    assert status3["rolled_back"] is False
    assert len([c for c in r3.calls if c[:1] == ["compose"]]) == 1


# Task 08 (RV-26): the Python watchdog decision model (WATCHDOG/_WatchdogLogic,
# watchdog_recreate_argv) was removed - production never used it; the real
# watchdog is packaging/dockerctl-watchdog.sh (tests/review/test_rv_11_*).
