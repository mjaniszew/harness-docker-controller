"""P3fix major 5 (kept on the task-03 protocol): a FAILED rollback `up`
raises after the rollback event is recorded; a healthy rollback succeeds.
Task 03 (RV-12, intentional rewrite): verb-scripted runner for the fixed
driver (running image first, health polling, no 'docker' prefix)."""

import json
import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from dockerctl.selfupdate import LAST_GOOD_TAG, SelfUpdateDriver, SelfUpdateError  # noqa: E402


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


def _driver(r, tmp_path):
    return SelfUpdateDriver(runner=r, state_path=str(tmp_path / "last-good.jsonl"),
                            project_dir=str(tmp_path), sleep=lambda s: None)


def _events(tmp_path):
    return [json.loads(l).get("event") for l in (tmp_path / "last-good.jsonl").read_text().splitlines()
            if "tag" in json.loads(l)]


def test_rollback_up_rc_nonzero_raises_and_still_records_rollback(tmp_path):
    r = ScriptRunner(health=("unhealthy",), up_rc=(0, 1))
    with pytest.raises(SelfUpdateError):
        _driver(r, tmp_path).self_update("bob-the-agent:1.0.4")
    assert _events(tmp_path)[-1] == "rollback"
    lines = (tmp_path / "last-good.jsonl").read_text().splitlines()
    assert json.loads(lines[-1])["inflight"] is False


def test_rollback_up_rc_zero_healthy_still_succeeds(tmp_path):
    r = ScriptRunner(health=("unhealthy", "healthy"), up_rc=(0, 0))
    res = _driver(r, tmp_path).self_update("bob-the-agent:1.0.4")
    assert res["rolled_back"] is True and res["health_known"] is True
    assert res["tag"] == LAST_GOOD_TAG
