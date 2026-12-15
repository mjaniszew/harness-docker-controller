"""RV-01: an agent token can approve its own confirm-gated operation.

Correct behaviour: the agent API (POST /v1/confirm) never accepts
``{"approve": id}``; approval is host-only (IntentStore / admin channel).
"""

import pytest

from _rv_helpers import CLEAN_COMPOSE, call, ctx, err_code, make_api

XF = pytest.mark.xfail(
    strict=True,
    reason="RV-01: agent can self-approve via /v1/confirm -> docs/tasks/01-confirm-gate-hardening.md",
)


def _pending_down_intent(api):
    status, body, _ = call(api, ctx("/v1/compose", body={"action": "down"}))
    assert status == 403 and err_code(body) == "confirm_required", body
    return body["error"]["fields"]["intent_id"]


@XF
def test_agent_cannot_approve_its_own_intent(tmp_path):
    (tmp_path / "compose.yaml").write_text(CLEAN_COMPOSE)
    api = make_api(tmp_path)
    intent_id = _pending_down_intent(api)
    status, body, _ = call(api, ctx("/v1/confirm", body={"approve": intent_id}))
    assert status == 403, "agent self-approval accepted: %s %r" % (status, body)


@XF
def test_self_approval_never_yields_a_token(tmp_path):
    (tmp_path / "compose.yaml").write_text(CLEAN_COMPOSE)
    api = make_api(tmp_path)
    intent_id = _pending_down_intent(api)
    call(api, ctx("/v1/confirm", body={"approve": intent_id}))
    status, body, _ = call(api, ctx("/v1/confirm", body={"intent_id": intent_id}))
    assert status == 403, "token issued after agent self-approval: %s %r" % (status, body)
