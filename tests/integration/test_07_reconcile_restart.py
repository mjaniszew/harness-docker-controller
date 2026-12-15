"""7. Boot reconcile across a daemon restart (RUNBOOK section Q).

Before ``docker restart dctl-it-daemon``:
- a live /v1/run sleeper (dockerctl-run-<job>, labelled with its job id);
- an owned-prefix orphan WITHOUT a job id, created on the host:
  ``docker run --label dockerctl.owner=dockerctl --name dockerctl-run-deadbeef``.
After the restart the last ``reconcile_completed`` must report adopted >= 1
and reaped >= 1; the sleeper still exists (adopted), the orphan is gone.
"""

import json

import pytest

from itlib import DAEMON, ENABLED, RUN_TAG, SKIP_REASON, docker, inspect, log, wait_for

pytestmark = [pytest.mark.integration, pytest.mark.skipif(not ENABLED, reason=SKIP_REASON)]

ORPHAN = "dockerctl-run-deadbeef"


def test_reconcile_adopts_run_and_reaps_orphan(it_env):
    foreign = [n for n in docker("ps", "-a", "--filter", "label=dockerctl.owner=dockerctl",
                                 "--format", "{{.Names}}").stdout.split()
               if n not in it_env.containers]
    if foreign:
        pytest.skip("foreign dockerctl-owned containers present %s; refusing to restart-reconcile" % foreign)

    r = it_env.agent("emit(res(c.run(%r, ['sleep', '45'], ttl_s=60)))" % RUN_TAG)
    log("agent: POST /v1/run %s sleep 45 -> %s %s" % (RUN_TAG, r["status"], r["body"]))
    assert r["status"] == 202, r
    sleeper = it_env.track_container(r["body"]["container"])
    try:
        wait_for(lambda: inspect(sleeper, "{{.State.Running}}") == "true", 30, what="sleeper running")
        it_env.track_container(ORPHAN)
        docker("run", "-d", "--name", ORPHAN, "--label", "dockerctl.owner=dockerctl", "--network", "none",
               RUN_TAG, "sleep", "300")
        log("host: orphan %s (owner label, no job id) running=%s" % (
            ORPHAN, inspect(ORPHAN, "{{.State.Running}}")))

        n_started = len(it_env.daemon_events("daemon_started"))
        n_recon = len(it_env.daemon_events("reconcile_completed"))
        docker("restart", "-t", "5", DAEMON)
        it_env.wait_daemon_started(count=n_started + 1)
        wait_for(lambda: len(it_env.daemon_events("reconcile_completed")) > n_recon, 30,
                 what="reconcile_completed after restart")
        recon = it_env.daemon_events("reconcile_completed")[-1]
        counts = recon.get("fields") or {}
        log("host: after docker restart %s: %s" % (DAEMON, json.dumps(recon)))
        log("host: sleeper %s state=%s; orphan %s present=%s" % (
            sleeper, inspect(sleeper, "{{.State.Status}}"), ORPHAN, inspect(ORPHAN, "{{.Id}}") is not None))
        assert counts.get("adopted", 0) >= 1 and counts.get("reaped", 0) >= 1, recon
        assert inspect(sleeper, "{{.State.Status}}") is not None, "adopted run container must survive"
        wait_for(lambda: inspect(ORPHAN, "{{.Id}}") is None, 15, what="orphan reaped")
        h = it_env.agent("emit(res(c.health()))")
        assert h["status"] == 200, h
    finally:
        # adopted runs lose their epilogue (RUNBOOK Q known limitation): remove on the host
        docker("rm", "-f", sleeper, ORPHAN, check=False, quiet=True)
