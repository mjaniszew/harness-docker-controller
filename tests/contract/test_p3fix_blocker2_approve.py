"""Task 01 (RV-01) SUPERSEDES the P3-fix blocker-2 binding below: approval
over HTTP is now REFUSED (403 approval_not_allowed) on every listener --
the host-side dockerctl-confirm helper writes approvals straight into the
IntentStore. The tests were intentionally inverted; the history follows.

P3-fix RED-FIRST tests for BLOCKER 2: the shipped host-side approve
channel can never complete approval end-to-end.

Review evidence: confirm_helper.approve (repo root confirm_helper.py:60-84)
POSTs the step-3 body {"approve": <intent_id>} to POST /v1/confirm, but
ApiComposeConfirm._confirm handles ONLY {"op","payload"} (step 1) and
{"intent_id"} (step 2) - the helper body falls into step 1 with op=None
-> 400 invalid_argument. Contract tests passed only via the in-process
store.approve() backdoor (contract_helpers.py:223-227).

RED binding (WP2): POST /v1/confirm MUST accept the helper's approve
step-3 body {"approve": intent_id} -> 200 on first approval (403 on an
unknown/expired intent, mirrored from the store's own accept/reject),
and the END-TO-END gate flow must drive an intent through HTTP using
ONLY that body shape. These tests BAN the in-process
handle._gate.approve() backdoor: they assert the helper-shaped HTTP
round-trip (a local urllib call against the same URL/port the helper
uses via contract_helpers._BASE_URL) drives every approval below.
"""

import json
import pathlib
import ssl
import sys
import time
import urllib.error
import urllib.request

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))


@pytest.fixture()
def cdc():
    from tests.contract import contract_helpers

    with contract_helpers.compose_daemon() as h:
        yield h


def _post_confirm(cdc, body, token=None):
    """The helper's exact wire shape: https://127.0.0.1:<port>/v1/confirm
    with Bearer auth over the session CA (system trust on loopback)."""
    import tests.contract.contract_helpers as ch

    url = ch._BASE_URL + "/v1/confirm"
    data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST")
    req.add_header("Authorization", "Bearer " + (token or cdc.token))
    req.add_header("Content-Type", "application/json")
    ctx = ssl._create_unverified_context()  # contract loopback: no CA load
    try:
        with urllib.request.urlopen(req, timeout=10, context=ctx) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def test_http_approve_body_refused_intent_stays_pending(cdc):
    """RV-01: the {"approve": id} body over HTTP is refused (403
    approval_not_allowed) and never marks the intent approved."""
    status, body = _post_confirm(
        cdc, {"op": "compose.down", "payload": {"action": "down"}}
    )
    assert status == 202, body
    intent_id = body["intent_id"]
    status, body = _post_confirm(cdc, {"approve": intent_id})
    assert status == 403 and body["error"]["code"] == "approval_not_allowed", body
    eff = cdc._gate.get_intent(intent_id)
    assert eff is not None and not eff.get("approved"), eff
    status, body = _post_confirm(cdc, {"intent_id": intent_id})
    assert status == 403 and body["error"]["code"] == "confirm_expired", body


def test_http_approve_unknown_intent_refused(cdc):
    """Unknown intent ids get the same refusal (no oracle)."""
    status, body = _post_confirm(cdc, {"approve": "int-unknown-000"})
    assert status == 403
    assert body["error"]["code"] == "approval_not_allowed"


def test_full_gate_with_host_side_store_approval(cdc):
    """intent -> host-side store approval -> token -> execute -> single
    use, with approval ONLY through the host-side store path."""
    status, body = _post_confirm(
        cdc, {"op": "compose.down", "payload": {"action": "down"}}
    )
    intent_id = body["intent_id"]
    status, body = cdc.client.request(
        "POST", "/v1/compose", token=cdc.token,
        body=json.dumps({"action": "down"}),
    )
    assert status == 403 and body["error"]["code"] == "confirm_required"
    assert cdc.approve_intent(intent_id) == 200
    status, body = _post_confirm(cdc, {"intent_id": intent_id})
    assert status == 201, body
    token = body["confirmation_token"]
    status, body = _post_confirm(cdc, {"intent_id": intent_id})
    assert status == 403, "second token issued for one approval"
    status, body = cdc.client.request(
        "POST", "/v1/compose", token=cdc.token,
        body=json.dumps({"action": "down", "confirmation_token": token}),
    )
    assert status == 202, body
    status, body = cdc.client.request(
        "POST", "/v1/compose", token=cdc.token,
        body=json.dumps({"action": "down", "confirmation_token": token}),
    )
    assert status == 403 and body["error"]["code"] == "confirm_expired"
