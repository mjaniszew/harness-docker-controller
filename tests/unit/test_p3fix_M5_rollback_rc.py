"""P3fix MAJOR 5 (RED-first), pinned at HEAD a7662a2: the rollback
compose `up` return value is ignored (selfupdate.py row 20 branch) so a
FAILED rollback up (rc=1) still yields rolled_back=True /
"rollback recorded" false success. These tests pin fail-closed: a failed
rollback up raises SelfUpdateError (code upstream_error, clear
"rollback ... failed" wording) AFTER the rollback event is still
appended to the state file, with the last-good-pinned compose up
attempted exactly once. Self-contained plain slot-consuming Recorder
(tiny pattern copied from tests/unit/test_selfupdate_driver.py, NOT
imported from it); ordering contract: cutover up -> inspect ->
rollback up -> inspect.
"""

import json
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from dockerctl.selfupdate import (  # noqa: E402
    SelfUpdateError,
    SelfUpdateDriver,
    LAST_GOOD_TAG,
)

RB_OVERRIDE = "override-bob-the-agent:last-good.yaml"


class Recorder:
    """Minimal recorded runner (rc, stdout, stderr 3-tuples)."""

    def __init__(self, results=None):
        self.calls = []
        self._results = list(results or [])

    def __call__(self, argv, timeout_s=None):
        self.calls.append([str(t) for t in argv])
        if self._results:
            return self._results.pop(0)
        return (0, "", "")


def _driver(rec, tmp_path):
    return SelfUpdateDriver(
        runner=rec,
        state_path=str(tmp_path / "last-good.jsonl"),
        project_dir="/host/opt/data/projects/bob-the-agent",
        compose_files=("compose.yaml",),
    )


def _inspect(status):
    return (0, json.dumps([{"State": {"Health": {"Status": status}}}]), "")


def _spy_append(monkeypatch, events):
    import dockerctl.selfupdate as su

    real = su._append_state

    def spy(path, tag, digest, ts=None, event=None):
        events.append(event)
        return real(path, tag, digest, ts, event)

    monkeypatch.setattr(su, "_append_state", spy)


def test_rollback_up_rc_nonzero_raises_and_still_records_rollback(tmp_path, monkeypatch):
    state = tmp_path / "last-good.jsonl"
    rec = Recorder(
        [
            (0, "", ""),  # tag (retag)
            (0, "sha256:m5" * 2, ""),  # image inspect digest lookup
            (0, "", ""),  # pull
            (0, "", ""),  # cutover compose up -d
            _inspect("unhealthy"),  # cutover inspect -> rollback
            (1, "", "boom"),  # rollback compose up -d FAILS (rc=1)
            (1, "", "inspect-broken"),  # post-rollback inspect would be rc!=0
        ]
    )
    events = []
    _spy_append(monkeypatch, events)
    drv = _driver(rec, tmp_path)
    raised = None
    try:
        drv.self_update(image="bob-the-agent:1.0.5", state_path=str(state))
    except SelfUpdateError as exc:
        raised = exc
    assert raised is not None, "failed rollback up must raise, not fake success"
    assert raised.code == "upstream_error"
    msg = str(raised).lower()
    assert "rollback" in msg and "failed" in msg, str(raised)

    argvs = [" ".join(c) for c in rec.calls]
    upcalls = [a for a in argvs if a.endswith(" up -d")]
    assert len(upcalls) == 2, upcalls
    rollback_up = upcalls[-1]
    assert LAST_GOOD_TAG in rollback_up
    assert RB_OVERRIDE in rollback_up
    assert sum(1 for a in upcalls if RB_OVERRIDE in a) == 1

    assert "update-started" in events
    assert "rollback" in events, events
    assert events[-1] == "rollback", events
    assert "update-done-unverified" not in events
    lines = state.read_text().splitlines()
    last = json.loads(lines[-1])
    assert last["tag"] == LAST_GOOD_TAG


def test_rollback_up_rc_zero_healthy_still_succeeds(tmp_path, monkeypatch):
    state = tmp_path / "last-good.jsonl"
    rec = Recorder(
        [
            (0, "", ""),  # tag (retag)
            (0, "sha256:m5c" * 2, ""),  # image inspect digest lookup
            (0, "", ""),  # pull
            (0, "", ""),  # cutover compose up -d
            _inspect("unhealthy"),  # cutover inspect -> rollback
            (0, "", ""),  # rollback compose up -d succeeds
            _inspect("healthy"),  # post-rollback inspect healthy
        ]
    )
    events = []
    _spy_append(monkeypatch, events)
    drv = _driver(rec, tmp_path)
    status = drv.self_update(image="bob-the-agent:1.0.5", state_path=str(state))
    assert status["rolled_back"] is True
    assert status["health_known"] is True
    assert status["tag"] == LAST_GOOD_TAG

    argvs = [" ".join(c) for c in rec.calls]
    upcalls = [a for a in argvs if a.endswith(" up -d")]
    assert len(upcalls) == 2, upcalls
    assert RB_OVERRIDE in upcalls[-1]
    assert "update-started" in events
    assert "rollback" in events
    assert events[-1] == "rollback", events
    assert not any(e.startswith("update-done") for e in events if e), events
    lines = state.read_text().splitlines()
    last = json.loads(lines[-1])
    assert last["tag"] == LAST_GOOD_TAG
