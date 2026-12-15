"""P3 RED tests - confirmation gate store + flock single-writer helper
(matrix rows 3-7; design SS8.6 guardrail (c), SS8.7 single-writer rule).

Rows 3-6: the gate store records intents pending + expiry host-side, issues a
one-time 10-min token only after host-side approval, and the token expires /
is single-use (store level; API-level rows 14-16 live in the contract tier).
Row 7: the confirm helper's flock acquisition is acquire-or-skip single-writer.
"""

import json
import pathlib
import sys
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from dockerctl.gate import IntentStore, TOKEN_TTL_S  # noqa: E402


def _store(tmp_path, clock=time.monotonic, ttl=600.0):
    return IntentStore(str(tmp_path / "confirm"), clock=clock, ttl_s=ttl)


def test_gate_intent_pending(tmp_path):
    st = _store(tmp_path)
    rec = st.create_intent(
        "compose.down", {"action": "down", "project": "bob-the-agent"},
        now=1000.0,
    )
    assert rec["intent_id"]
    assert rec["status"] == "pending_approval"
    assert rec["expires_at"] > 1000.0
    # deterministic read time (task 04 fix: get_intent() folds expiry against
    # the store clock; with time.monotonic the result depended on host uptime)
    read = st.get_intent(rec["intent_id"], now=1001.0)
    assert read["status"] == "pending_approval"
    # intent persisted host-side (the store survives object disposal): a NEW
    # store instance over the same directory reads the same record
    st2 = IntentStore(str(tmp_path / "confirm"), clock=time.monotonic, ttl_s=600.0)
    assert st2.get_intent(rec["intent_id"], now=1001.0)["status"] == "pending_approval"


def test_gate_approve_issues_token(tmp_path):
    st = _store(tmp_path)
    rec = st.create_intent("self-update", {"image": "bob-the-agent:1.0.4"}, now=1000.0)
    # before host-side approval: NO token
    assert st.issue_token(rec["intent_id"], now=1001.0, nonce=lambda: "nx") is None
    # host-side approve (the dockerctl-confirm helper path)
    assert st.approve(rec["intent_id"], now=1002.0) is True
    tok = st.issue_token(rec["intent_id"], now=1002.0, nonce=lambda: "tok123")
    assert tok is not None
    assert tok["confirmation_token"] == "tok123"
    assert tok["expires_in_s"] == int(600.0)
    # approval of an unknown intent is a failure, never True
    assert st.approve("no-such-intent", now=999.0) is False


def test_gate_token_single_use(tmp_path):
    st = _store(tmp_path)
    rec = st.create_intent("compose.down", {"action": "down"}, now=1000.0)
    st.approve(rec["intent_id"], now=1000.0)
    tok = st.issue_token(rec["intent_id"], now=1000.1, nonce=lambda: "t1")
    token = tok["confirmation_token"]
    # first consume: valid, returns the bound op + payload
    bound = st.consume(token, "compose.down", {"action": "down"}, now=1000.2)
    assert bound["intent_id"] == rec["intent_id"]
    # second consume: confirm_expired (None)
    assert st.consume(token, "compose.down", {"action": "down"}, now=1000.3) is None


def test_gate_token_expiry(tmp_path):
    st = _store(tmp_path)
    rec = st.create_intent("compose.down", {"action": "down"}, now=1000.0)
    st.approve(rec["intent_id"], now=1000.0)
    tok = st.issue_token(rec["intent_id"], now=1000.0, nonce=lambda: "t2")
    token = tok["confirmation_token"]
    # within TTL: valid
    assert st.consume(
        token, "compose.down", {"action": "down"},
        now=1000.0 + TOKEN_TTL_S - 1,
    ) is not None
    # a fresh token consumed after TTL: expired -> confirm_expired
    rec2 = st.create_intent("compose.down", {"action": "down"}, now=2000.0)
    st.approve(rec2["intent_id"], now=2000.0)
    tok2 = st.issue_token(rec2["intent_id"], now=2000.0, nonce=lambda: "t3")
    assert st.consume(
        tok2["confirmation_token"], "compose.down", {"action": "down"},
        now=2000.0 + TOKEN_TTL_S + 1,
    ) is None


def test_gate_binding_mismatch(tmp_path):
    """Token is bound to op + payload hash: executing a DIFFERENT request
    with it is confirm_expired (plan row: binding mismatch)."""
    st = _store(tmp_path)
    rec = st.create_intent("compose.down", {"action": "down"}, now=1000.0)
    st.approve(rec["intent_id"], now=1000.0)
    tok = st.issue_token(rec["intent_id"], now=1000.0, nonce=lambda: "t4")
    token = tok["confirmation_token"]
    # wrong op -> expired
    assert st.consume(token, "self-update", {"action": "down"}, now=1001.0) is None
    # wrong payload -> expired
    assert st.consume(
        token, "compose.down", {"action": "down", "force": True}, now=1001.0
    ) is None
    # right op + payload: still consumable within TTL (single-use is the
    # binding constraint) — exercised in test_gate_token_single_use.


def test_gate_intent_expiry_blocks_token(tmp_path):
    st = _store(tmp_path)
    rec = st.create_intent("compose.down", {"action": "down"}, now=1000.0, intent_ttl_s=60.0)
    assert st.approve(rec["intent_id"], now=1050.0) is True  # within intent TTL
    # token issue AFTER intent expiry: refused
    assert st.issue_token(rec["intent_id"], now=2000.0, nonce=lambda: "t6") is None
    # approve AFTER intent expiry: refused
    rec2 = st.create_intent("compose.down", {"action": "down"}, now=1000.0, intent_ttl_s=60.0)
    assert st.approve(rec2["intent_id"], now=2000.0) is False


def test_single_writer_flock_helper(tmp_path):
    """flock single-writer logic: acquire-or-SKIP without action (SS8.7,
    watchdog row 7). A second acquisition of a HELD lock must skip."""
    lock_path = str(tmp_path / "watchdog.lock")
    from dockerctl.gate import try_lock  # task 08: dockerctl/helper.py removed

    fh = try_lock(lock_path)
    assert fh is not None  # first writer holds it
    second = try_lock(lock_path)
    assert second is None  # busy -> SKIP (never wait, never overlap)
    fh.close()
    # after release the lock is acquirable again
    third = try_lock(lock_path)
    assert third is not None
    third.close()
