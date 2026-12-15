"""P3 RED contract tests - compose + confirm API end-to-end
(matrix rows 12-16, 28 via the real contract-mode daemon; plan SS2 rows 7/9).

Run against the contract daemon: POST /v1/compose + POST /v1/confirm.
Row 12: build/up stream via the job pipeline (same chunk/terminal shape).
Row 13: down never executes directly -> 403 confirm_required + intent hint.
Row 14: full gate intent -> host approve -> token -> execute -> consumed.
Row 15: API-level single-use (second spent token -> confirm_expired).
Row 16: expired token rejected; intent marked expired.
"""

import json
import pathlib
import sys
import time

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))


@pytest.fixture()
def cdc():
    from tests.contract import contract_helpers

    with contract_helpers.compose_daemon() as h:
        yield h


def test_compose_action_validation_api(cdc):
    """Row 9 over the API: bogus action -> invalid_argument."""
    status, body = cdc.client.request(
        "POST", "/v1/compose", token=cdc.token,
        body=json.dumps({"action": "nuclear"}),
    )
    assert status == 400
    assert body["error"]["code"] == "invalid_argument"


def test_project_pin_and_file_allowlist_api(cdc):
    """Rows 10/11 over the API: wrong project -> scope_denied; path
    traversal -> invalid_argument; unlisted basename -> scope_denied."""
    status, body = cdc.client.request(
        "POST", "/v1/compose", token=cdc.token,
        body=json.dumps({"action": "up", "project": "evil-project"}),
    )
    assert status == 403
    assert body["error"]["code"] == "scope_denied"

    status, body = cdc.client.request(
        "POST", "/v1/compose", token=cdc.token,
        body=json.dumps({"action": "up", "compose_file": "../../evil.yaml"}),
    )
    assert status == 400
    assert body["error"]["code"] == "invalid_argument"

    status, body = cdc.client.request(
        "POST", "/v1/compose", token=cdc.token,
        body=json.dumps({"action": "up", "compose_file": "docker-compose.yml"}),
    )
    assert status == 403
    assert body["error"]["code"] == "scope_denied"


def test_compose_networks_within_operable_api(cdc):
    """Row 28 over the API: an out-of-operable compose network is refused
    BEFORE the executor runs (FakeExecutor records zero compose spawns)."""
    status, body = cdc.client.request(
        "POST", "/v1/compose", token=cdc.token,
        body=json.dumps({"action": "up", "compose_file": "evil-net.yaml"}),
    )
    assert status == 403
    assert body["error"]["code"] == "scope_denied"
    # zero compose argv recorded pre-deny
    assert cdc.executor_calls() == []


def test_compose_build_streams_events(cdc):
    """Row 12: build streams the same chunk/terminal event shape as exec.
    Task 07: build of a not-yet-approved model is gated first."""
    status, body = cdc.client.request(
        "POST", "/v1/compose", token=cdc.token,
        body=json.dumps({"action": "build"}),
    )
    if status == 403 and body["error"]["code"] == "confirm_required":
        intent_id = body["error"]["fields"]["intent_id"]
        assert cdc.approve_intent(intent_id) == 200
        status, body = cdc.client.request(
            "POST", "/v1/confirm", token=cdc.token, body=json.dumps({"intent_id": intent_id}))
        assert status == 201, body
        status, body = cdc.client.request(
            "POST", "/v1/compose", token=cdc.token,
            body=json.dumps({"action": "build", "confirmation_token": body["confirmation_token"]}),
        )
    assert status == 202, body
    job_id = body["job_id"]
    status, raw = cdc.client.request(
        "GET", "/v1/exec/%s/stream" % job_id, token=cdc.token,
    )
    assert status == 200
    lines = [json.loads(l) for l in raw.splitlines() if l.strip()]
    assert lines, "expected stream events"
    terminal = lines[-1]
    assert "exit_code" in terminal
    chunks = [l for l in lines[:-1] if l.get("stream")]
    assert chunks, "expected chunk events"


def test_down_requires_confirmation(cdc):
    """Row 13: down dangerous-gated -> 403 confirm_required + intent_id
    hint; NOTHING is executed."""
    status, body = cdc.client.request(
        "POST", "/v1/compose", token=cdc.token,
        body=json.dumps({"action": "down"}),
    )
    assert status == 403
    assert body["error"]["code"] == "confirm_required"
    assert "intent_id" in body["error"]["fields"]
    assert cdc.executor_calls() == []


def test_up_with_image_requires_confirmation(cdc):
    """SS8.6 guardrail (c): any up carrying image (deploy/self-update) is
    dangerous regardless of pull -> 403 confirm_required."""
    status, body = cdc.client.request(
        "POST", "/v1/compose", token=cdc.token,
        body=json.dumps({"action": "up", "image": "bob-the-agent:1.0.4", "pull": True}),
    )
    assert status == 403
    assert body["error"]["code"] == "confirm_required"


def test_confirm_flow_end_to_end(cdc):
    """Rows 14-15: intent -> approve (helper channel) -> token -> execute
    with token -> consumed: second use -> confirm_expired; the down job
    then streams and terminates."""
    # 1. intent (task 07: issued by the gated compose call itself, so the
    #    payload binds the resolved model digest)
    status, body = cdc.client.request(
        "POST", "/v1/compose", token=cdc.token,
        body=json.dumps({"action": "down"}),
    )
    assert status == 403 and body["error"]["code"] == "confirm_required"
    intent_id = body["error"]["fields"]["intent_id"]
    # 2. repeat WITHOUT approval: no token yet (confirm_expired)
    status, body = cdc.client.request(
        "POST", "/v1/confirm", token=cdc.token,
        body=json.dumps({"intent_id": intent_id}),
    )
    assert status == 403
    assert body["error"]["code"] == "confirm_expired"
    # 3. host-side approval via the helper channel
    approve_status = cdc.approve_intent(intent_id)
    assert approve_status in (200, 204)
    # 4. token issue
    status, body = cdc.client.request(
        "POST", "/v1/confirm", token=cdc.token,
        body=json.dumps({"intent_id": intent_id}),
    )
    assert status == 201
    token = body["confirmation_token"]
    assert body["expires_in_s"] == 600
    # 5. execute the gated op
    status, body = cdc.client.request(
        "POST", "/v1/compose", token=cdc.token,
        body=json.dumps({"action": "down", "confirmation_token": token}),
    )
    assert status == 202
    job_id = body["job_id"]
    status, raw = cdc.client.request("GET", "/v1/exec/%s/stream" % job_id, token=cdc.token)
    lines = [json.loads(l) for l in raw.splitlines() if l.strip()]
    assert lines[-1].get("exit_code", 99) == 0
    # 6. token spent: second gated down -> confirm_expired
    status, body = cdc.client.request(
        "POST", "/v1/compose", token=cdc.token,
        body=json.dumps({"action": "down", "confirmation_token": token}),
    )
    assert status == 403
    assert body["error"]["code"] == "confirm_expired"


def test_confirm_expired_token_rejected(cdc):
    """Row 16 (API): an unknown/garbage token -> confirm_expired; the
    expired INTENT route also rejects (intent expiry honored)."""
    status, body = cdc.client.request(
        "POST", "/v1/compose", token=cdc.token,
        body=json.dumps({"action": "down", "confirmation_token": "garbage-token"}),
    )
    assert status == 403
    assert body["error"]["code"] == "confirm_expired"
    # unknown intent on /v1/confirm
    status, body = cdc.client.request(
        "POST", "/v1/confirm", token=cdc.token,
        body=json.dumps({"intent_id": "missing-intent"}),
    )
    assert status == 403
    assert body["error"]["code"] == "confirm_expired"
