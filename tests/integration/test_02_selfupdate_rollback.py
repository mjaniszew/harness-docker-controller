"""2. Self-update rollback drill (RUNBOOK section D).

The pinned project's ``agent`` service (= [compose] agent_service) is started
on the host; the client calls run INSIDE that service container, so
/v1/self/update resolves the caller to it. Update to dctl-it-agent:bad (its
healthcheck fails) -> host approval -> the daemon's SelfUpdateDriver tags
dctl-it-agent:last-good, recreates, sees unhealthy and rolls back to
:last-good. Verified on the host (image, image id, health) and in
last-good.jsonl, then the job (exit 1, 'rollback' in its stream) from the
recreated agent.
"""

import json
import os

import pytest

from itlib import (AGENT, AGENT_BAD, AGENT_LAST, ENABLED, SKIP_REASON, inspect, log, wait_for)

pytestmark = [pytest.mark.integration, pytest.mark.skipif(not ENABLED, reason=SKIP_REASON)]


def _records(path):
    out = []
    if os.path.exists(path):
        for line in open(path).read().splitlines():
            try:
                out.append(json.loads(line))
            except ValueError:
                pass
    return out


def _health():
    return inspect(AGENT, "{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}")


@pytest.fixture
def agent_service(it_env):
    it_env.compose(it_env.proj, "up", "-d", "agent")
    try:
        wait_for(lambda: _health() == "healthy", 60, what="agent healthy")
        log("host: compose up -d agent -> %s healthy, image=%s" % (
            AGENT, inspect(AGENT, "{{.Config.Image}}")))
        # the daemon's membership cache refreshes on miss; absorb it once
        it_env.agent("emit(res(c.health()))", container=AGENT)
        yield AGENT
    finally:
        it_env.compose(it_env.proj, "down", "--timeout", "1", check=False)


def test_selfupdate_rollback_drill(it_env, agent_service):
    lg_path = os.path.join(it_env.state, "last-good.jsonl")
    before = _records(lg_path)
    done0 = sum(1 for r in before if r.get("inflight") is False)
    old_id = inspect(AGENT, "{{.Id}}")

    first = it_env.agent("emit(res(c.self_update(%r)))" % AGENT_BAD, container=AGENT)
    log("agent(%s): POST /v1/self/update %s -> %s %s" % (AGENT, AGENT_BAD, first["status"], first["code"]))
    assert first["status"] == 403 and first["code"] == "confirm_required", first
    it_env.approve(first["fields"]["intent_id"])

    second = it_env.agent("""
red = c.confirm_redeem(%r)
tok = (red.body or {}).get("confirmation_token") if isinstance(red.body, dict) else None
r = c.self_update(%r, confirmation_token=tok)
emit({"redeem": red.status, "has_token": bool(tok), "op": res(r)})
""" % (first["fields"]["intent_id"], AGENT_BAD), container=AGENT)
    log("agent: redeem -> %s; self/update with token -> %s %s" % (
        second["redeem"], second["op"]["status"], second["op"]["body"]))
    assert second["redeem"] == 201 and second["op"]["status"] == 202, second
    job_id = second["op"]["body"]["job_id"]

    def finished():
        recs = _records(lg_path)
        return sum(1 for r in recs if r.get("inflight") is False) > done0
    wait_for(finished, 180, interval=1, what="last-good.jsonl inflight:false")
    wait_for(lambda: _health() == "healthy", 60, what="rolled-back agent healthy")

    recs = _records(lg_path)[len(before):]
    events = [r.get("event") for r in recs if r.get("event")]
    img = inspect(AGENT, "{{.Config.Image}}")
    img_id = inspect(AGENT, "{{.Image}}")
    lg_id = inspect(AGENT_LAST, "{{.Id}}")
    log("host: last-good.jsonl new records: %s" % json.dumps(recs))
    log("host: %s now image=%s id=%s (v1 id=%s, last-good id=%s) health=%s container changed=%s" % (
        AGENT, img, img_id[7:19], it_env.ids["v1"][7:19], (lg_id or "absent")[7:19], _health(),
        inspect(AGENT, "{{.Id}}") != old_id))
    assert "update-started" in events and "rollback" in events, events
    assert "update-done" not in events, events
    assert img == AGENT_LAST and img_id == it_env.ids["v1"] and lg_id == it_env.ids["v1"]

    job = it_env.agent("""
j = poll(%r, deadline=60)
emit({"job": j, "stream": stream_text(%r)})
""" % (job_id, job_id), container=AGENT)
    log("agent (recreated): self-update job state=%s exit=%s; 'rollback' in stream=%s" % (
        job["job"].get("state"), job["job"].get("exit_code"), "rollback" in job["stream"]["stdout"]))
    assert job["job"]["state"] == "exited" and job["job"]["exit_code"] == 1, job
    assert "rollback" in job["stream"]["stdout"]
