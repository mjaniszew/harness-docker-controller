"""4. /v1/run auto-removal (RUNBOOK section N): alpine echo -> exited 0, the
output is in the job stream, and the dockerctl-run-* container is gone."""

import pytest

from itlib import ENABLED, RUN_TAG, SKIP_REASON, docker, inspect, log, wait_for

pytestmark = [pytest.mark.integration, pytest.mark.skipif(not ENABLED, reason=SKIP_REASON)]


def test_run_echo_is_removed(it_env):
    r = it_env.agent("""
r = c.run(%r, ["echo", "run-marker-it"], ttl_s=30)
b = r.body if isinstance(r.body, dict) else {}
j = poll(b.get("job_id"), deadline=60) if r.status == 202 else None
emit({"run": res(r), "job": j, "stream": stream_text(b["job_id"]) if j else None})
""" % RUN_TAG)
    run = r["run"]
    log("agent: POST /v1/run %s echo run-marker-it -> %s %s" % (RUN_TAG, run["status"], run["body"]))
    assert run["status"] == 202, run
    name = run["body"]["container"]
    it_env.track_container(name)
    assert name.startswith("dockerctl-run-")
    log("agent: job state=%s exit=%s stdout=%r" % (r["job"]["state"], r["job"]["exit_code"],
                                                   r["stream"]["stdout"]))
    assert r["job"]["state"] == "exited" and r["job"]["exit_code"] == 0
    assert "run-marker-it" in r["stream"]["stdout"]
    wait_for(lambda: inspect(name, "{{.Id}}") is None, 30, what="%s removed" % name)
    left = docker("ps", "-a", "--filter", "name=%s" % name, "--format", "{{.Names}}").stdout.strip()
    log("host: docker ps -a --filter name=%s -> %r (removed)" % (name, left))
    assert left == ""
