"""P3fix MAJOR 6 (RED-first), pinned at a7662a2..d7c902e: on an
UNVERIFIABLE cutover health verdict (inspect rc!=0 or absent/garbage
Health payload -> verdict None) the driver cleared the in-flight marker
AND declared update-done-unverified success (rolled_back=False) —
neither a fail-closed rollback nor an honest in-flight window. Binding
adjudication (P3 review major 6): FAIL-CLOSED ROLLBACK on verdict=None
— roll back to the recorded last-good (second compose up pinned by the
last-good override), rolled_back=True, health_known=False, NO
'update-done-unverified' event, 'rollback' event appended. SS8.6/SS8.7;
watchdog remains the backstop. Self-contained Recorder runner.
"""

import json
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from dockerctl.selfupdate import (  # noqa: E402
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


def test_unverifiable_cutover_fails_closed_to_last_good_rollback(tmp_path, monkeypatch):
    state = tmp_path / "last-good.jsonl"
    rec = Recorder(
        [
            (0, "", ""),  # tag (retag)
            (0, "sha256:m6" * 2, ""),  # image inspect digest lookup
            (0, "", ""),  # pull
            (0, "", ""),  # cutover compose up -d
            (0, json.dumps([{"State": {"RestartCount": 1}}]), ""),  # inspect: NO Health payload -> verdict None
            (0, "", ""),  # rollback compose up -d (pinned last-good)
            (1, "", "inspect-unavailable"),  # re-inspect unavailable -> health_known False
        ]
    )
    events = []
    _spy_append(monkeypatch, events)
    drv = _driver(rec, tmp_path)
    status = drv.self_update(image="bob-the-agent:1.1.0", state_path=str(state))
    assert status["rolled_back"] is True, status
    assert status["health_known"] is False, status
    assert status["tag"] == LAST_GOOD_TAG, status

    argvs = [" ".join(c) for c in rec.calls]
    upcalls = [a for a in argvs if a.endswith(" up -d")]
    assert len(upcalls) == 2, upcalls
    assert RB_OVERRIDE in upcalls[-1], upcalls[-1]
    assert sum(1 for a in upcalls if RB_OVERRIDE in a) == 1

    assert "update-done-unverified" not in events, events
    assert events[-1] == "rollback", events
    assert "rollback" in events, events
    text = state.read_text()
    assert "update-done-unverified" not in text
    lines = text.splitlines()
    last = json.loads(lines[-1])
    assert last["tag"] == LAST_GOOD_TAG


def test_verified_healthy_cutover_unchanged(tmp_path, monkeypatch):
    state = tmp_path / "last-good.jsonl"
    rec = Recorder(
        [
            (0, "", ""),  # tag (retag)
            (0, "sha256:m6h" * 2, ""),  # image inspect digest lookup
            (0, "", ""),  # pull
            (0, "", ""),  # cutover compose up -d
            _inspect("healthy"),  # cutover inspect -> verdict True
        ]
    )
    events = []
    _spy_append(monkeypatch, events)
    drv = _driver(rec, tmp_path)
    status = drv.self_update(image="bob-the-agent:1.1.1", state_path=str(state))
    assert status["rolled_back"] is False, status
    assert status["health_known"] is True, status
    assert status["tag"] == "bob-the-agent:1.1.1", status

    argvs = [" ".join(c) for c in rec.calls]
    upcalls = [a for a in argvs if a.endswith(" up -d")]
    assert len(upcalls) == 1, upcalls
    assert "update-done" in events, events
    assert "rollback" not in events, events
    assert "update-done-unverified" not in events, events
    text = state.read_text()
    assert "update-done-unverified" not in text
    lines = text.splitlines()
    last = json.loads(lines[-1])
    assert last["tag"] == "bob-the-agent:1.1.1"


def test_explicit_unhealthy_cutover_rolls_back_unchanged(tmp_path, monkeypatch):
    state = tmp_path / "last-good.jsonl"
    rec = Recorder(
        [
            (0, "", ""),  # tag (retag)
            (0, "sha256:m6u" * 2, ""),  # image inspect digest lookup
            (0, "", ""),  # pull
            (0, "", ""),  # cutover compose up -d
            _inspect("unhealthy"),  # cutover inspect -> explicit unhealthy
            (0, "", ""),  # rollback compose up -d (pinned last-good)
            _inspect("healthy"),  # re-inspect healthy
        ]
    )
    events = []
    _spy_append(monkeypatch, events)
    drv = _driver(rec, tmp_path)
    status = drv.self_update(image="bob-the-agent:1.1.2", state_path=str(state))
    assert status["rolled_back"] is True, status
    assert status["tag"] == LAST_GOOD_TAG, status

    argvs = [" ".join(c) for c in rec.calls]
    upcalls = [a for a in argvs if a.endswith(" up -d")]
    assert len(upcalls) == 2, upcalls
    assert RB_OVERRIDE in upcalls[-1]
    assert events[-1] == "rollback", events
    assert "rollback" in events, events
    assert "update-done-unverified" not in events, events
    lines = state.read_text().splitlines()
    last = json.loads(lines[-1])
    assert last["tag"] == LAST_GOOD_TAG
