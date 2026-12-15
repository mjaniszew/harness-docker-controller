"""1. Gated compose up/down of the pinned (throwaway, compliant) project.

up of a never-approved model digest -> 403 confirm_required -> HOST approves
(dockerctl-confirm in the daemon container) -> agent redeems -> 202 -> the
host sees dctl-it-web running; then down through the same approval path ->
the host sees it gone.
"""

import os

import pytest

from itlib import ENABLED, SKIP_REASON, WEB, inspect, log, wait_for

pytestmark = [pytest.mark.integration, pytest.mark.skipif(not ENABLED, reason=SKIP_REASON)]


def _gated(env, action, service=None):
    args = "%r, service=%r" % (action, service)
    first = env.agent("emit(res(c.compose(%s)))" % args)
    log("agent: POST /v1/compose %s (no token) -> %s %s" % (action, first["status"], first["code"]))
    assert first["status"] == 403 and first["code"] == "confirm_required", first
    intent = first["fields"]["intent_id"]
    env.approve(intent)
    second = env.agent("""
red = c.confirm_redeem(%r)
tok = (red.body or {}).get("confirmation_token") if isinstance(red.body, dict) else None
r = c.compose(%s, confirmation_token=tok)
job = poll(r.body["job_id"]) if r.status == 202 else None
emit({"redeem": red.status, "has_token": bool(tok), "op": res(r), "job": job})
""" % (intent, args))
    log("agent: redeem -> %s (token issued=%s); compose %s with token -> %s; job=%s/%s" % (
        second["redeem"], second["has_token"], action, second["op"]["status"],
        (second["job"] or {}).get("state"), (second["job"] or {}).get("exit_code")))
    assert second["redeem"] == 201 and second["has_token"], second
    assert second["op"]["status"] == 202, second
    assert second["job"]["state"] == "exited" and second["job"]["exit_code"] == 0, second
    return second


def test_compose_up_down_gated(it_env):
    assert inspect(WEB, "{{.State.Status}}") is None, "web must not exist before up"
    _gated(it_env, "up", service="web")
    state = wait_for(lambda: inspect(WEB, "{{.State.Status}}") == "running", 30, what="web running")
    labels = inspect(WEB, '{{index .Config.Labels "com.docker.compose.project"}}')
    log("host: %s running=%s compose project=%s" % (WEB, state, labels))
    assert labels == "dctl-it-proj"
    approved = os.path.join(it_env.state, "compose", "approved.json")
    assert os.path.exists(approved), "approved digest must be stored after a gated up"

    _gated(it_env, "down")
    wait_for(lambda: inspect(WEB, "{{.State.Status}}") is None, 30, what="web removed")
    log("host: %s is gone after the host-approved compose down" % WEB)
