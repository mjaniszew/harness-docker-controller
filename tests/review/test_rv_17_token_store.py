"""RV-17: the confirm token store is not one-time and not reboot-safe.

Correct behaviour: one approval yields exactly one token; concurrent
consumes of one token succeed at most once; persisted expiry survives a
monotonic-clock reset (host reboot).
"""

import threading
from types import SimpleNamespace

import pytest



def test_token_issued_once_per_approval(tmp_path):
    from dockerctl.gate import IntentStore

    store = IntentStore(str(tmp_path))
    intent = store.create_intent("compose.down", {"action": "down"})
    assert store.approve(intent["intent_id"])
    assert store.issue_token(intent["intent_id"]) is not None
    assert store.issue_token(intent["intent_id"]) is None, "second token issued for one approval"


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


def test_legacy_monotonic_rows_are_expired(tmp_path):
    """Rows persisted by the old monotonic clock (expires_at ~ uptime
    seconds) must never be honoured by the wall-clock store."""
    import json
    from dockerctl.gate import IntentStore

    (tmp_path / "intents.jsonl").write_text(json.dumps({
        "intent_id": "int-legacy", "op": "compose.down", "payload_binding": "x",
        "status": "pending_approval", "created_at": 5000.0, "expires_at": 5600.0,
        "approved": False,
    }) + "\n")
    store = IntentStore(str(tmp_path))
    assert store.approve("int-legacy") is False
    assert store.issue_token("int-legacy") is None


def test_intent_bound_to_creating_identity(tmp_path):
    from dockerctl.gate import IntentStore

    store = IntentStore(str(tmp_path))
    payload = {"action": "down"}
    intent = store.create_intent("compose.down", payload, owner="config:aaa")
    assert store.approve(intent["intent_id"])
    assert store.issue_token(intent["intent_id"], identity="config:bbb") is None
    tok = store.issue_token(intent["intent_id"], identity="config:aaa")
    assert tok is not None
    assert store.consume(tok["confirmation_token"], "compose.down", payload, identity="config:bbb") is None
    assert store.consume(tok["confirmation_token"], "compose.down", payload, identity="config:aaa") is not None


def test_api_refuses_token_redemption_by_other_identity(tmp_path):
    from _rv_helpers import CLEAN_COMPOSE, call, ctx, err_code, make_api

    (tmp_path / "compose.yaml").write_text(CLEAN_COMPOSE)
    api = make_api(tmp_path)
    status, body, _ = call(api, ctx("/v1/compose", body={"action": "down"}), identity="config:" + "a" * 64)
    intent_id = body["error"]["fields"]["intent_id"]
    assert api._gate_store().approve(intent_id)
    status, body, _ = call(api, ctx("/v1/confirm", body={"intent_id": intent_id}), identity="config:" + "b" * 64)
    assert status == 403 and err_code(body) == "confirm_expired", body
    status, body, _ = call(api, ctx("/v1/confirm", body={"intent_id": intent_id}), identity="config:" + "a" * 64)
    assert status == 201, body
