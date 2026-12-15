"""RV-17: the confirm token store is not one-time and not reboot-safe.

Correct behaviour: one approval yields exactly one token; concurrent
consumes of one token succeed at most once; persisted expiry survives a
monotonic-clock reset (host reboot).
"""

import threading
from types import SimpleNamespace

import pytest

XF = pytest.mark.xfail(
    strict=True,
    reason="RV-17: token reissue / non-atomic consume / monotonic expiry -> docs/tasks/01-confirm-gate-hardening.md",
)


@XF
def test_token_issued_once_per_approval(tmp_path):
    from dockerctl.gate import IntentStore

    store = IntentStore(str(tmp_path))
    intent = store.create_intent("compose.down", {"action": "down"})
    assert store.approve(intent["intent_id"])
    assert store.issue_token(intent["intent_id"]) is not None
    assert store.issue_token(intent["intent_id"]) is None, "second token issued for one approval"


@XF
def test_concurrent_consume_succeeds_once(tmp_path):
    from dockerctl.gate import IntentStore

    store = IntentStore(str(tmp_path))
    payload = {"action": "down"}
    intent = store.create_intent("compose.down", payload)
    store.approve(intent["intent_id"])
    token = store.issue_token(intent["intent_id"])["confirmation_token"]

    barrier = threading.Barrier(2)
    real_read_all = store._read_all

    def racing_read_all(name):
        out = real_read_all(name)
        if name == "tokens.jsonl":
            try:
                barrier.wait(timeout=1.0)
            except threading.BrokenBarrierError:
                pass
        return out

    store._read_all = racing_read_all
    results = []

    def consume():
        results.append(store.consume(token, "compose.down", payload))

    threads = [threading.Thread(target=consume) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert sum(r is not None for r in results) == 1, results


@XF
def test_expiry_survives_monotonic_reset(tmp_path, monkeypatch):
    """Intent approved at monotonic 1e6; host reboots an hour later
    (monotonic restarts at 5.0, wall clock advanced 3600 s): expired."""
    import dockerctl.gate as gate

    wall0 = 1_800_000_000.0
    monkeypatch.setattr(gate, "time", SimpleNamespace(monotonic=lambda: 1e6, time=lambda: wall0))
    before = gate.IntentStore(str(tmp_path))
    intent = before.create_intent("compose.down", {"action": "down"})
    assert before.approve(intent["intent_id"])

    monkeypatch.setattr(gate, "time", SimpleNamespace(monotonic=lambda: 5.0, time=lambda: wall0 + 3600))
    after = gate.IntentStore(str(tmp_path))
    assert after.issue_token(intent["intent_id"]) is None, "stale intent honoured after reboot"
