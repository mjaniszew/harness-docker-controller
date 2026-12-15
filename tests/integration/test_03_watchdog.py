"""3. Watchdog dry-run (packaging/dockerctl-watchdog.sh, RUNBOOK section E).

A throwaway compose project ``dctl-it-wd`` runs a stub agent whose
healthcheck always fails (dctl-it-agent:bad, network_mode none). The real
watchdog script runs once inside a throwaway container of the packaged image
(debian + docker CLI/compose + flock) with the socket mounted,
DOCKERCTL_FAIL_THRESHOLD=1 and DOCKERCTL_START_PERIOD_S=0:

- last-good.jsonl names a PRESENT image (dctl-it-agent:v1) -> ``recreate``
  and the stub now runs v1;
- last-good.jsonl names a missing tag AND digest -> ``no_last_good_image``,
  no action (container untouched), incident recorded.
"""

import json
import os
import shutil
import time

import pytest

from itlib import (AGENT_BAD, AGENT_V1, ENABLED, IMAGE, REPO, SKIP_REASON, docker, inspect, log,
                   wait_for)

pytestmark = [pytest.mark.integration, pytest.mark.skipif(not ENABLED, reason=SKIP_REASON)]

STUB = "dctl-it-wdagent"
WD_PROJECT = "dctl-it-wd"


def _health():
    return inspect(STUB, "{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}")


@pytest.fixture
def wd(it_env):
    base = os.path.join(it_env.tmp, "wd")
    proj = os.path.join(base, "proj")
    state = os.path.join(base, "state")
    os.makedirs(proj, exist_ok=True)
    os.makedirs(state, exist_ok=True)
    shutil.copy(str(REPO / "packaging/dockerctl-watchdog.sh"), os.path.join(base, "dockerctl-watchdog.sh"))
    with open(os.path.join(proj, "compose.yaml"), "w") as fh:
        fh.write("""name: {p}
services:
  wdagent:
    image: {bad}
    container_name: {stub}
    init: true
    network_mode: none
    command: ["python", "-c", "import time; time.sleep(10**9)"]
    healthcheck:
      test: ["CMD", "python", "-c", "import os,sys; sys.exit(1 if os.path.exists('/BAD') else 0)"]
      interval: 1s
      timeout: 2s
      retries: 1
      start_period: 1s
""".format(p=WD_PROJECT, bad=AGENT_BAD, stub=STUB))
    it_env.track_container(STUB)
    it_env.compose_projects.append(proj)
    try:
        yield {"base": base, "proj": proj, "state": state}
    finally:
        it_env.compose(proj, "down", "--timeout", "1", check=False)


def _up_unhealthy(it_env, wd):
    it_env.compose(wd["proj"], "up", "-d", "--force-recreate", "wdagent")
    wait_for(lambda: _health() == "unhealthy", 60, what="stub unhealthy")
    time.sleep(2)  # uptime must exceed DOCKERCTL_START_PERIOD_S=0
    return inspect(STUB, "{{.Id}}")


def _last_good(wd, tag, digest):
    with open(os.path.join(wd["state"], "last-good.jsonl"), "w") as fh:
        fh.write(json.dumps({"inflight": True, "ts": "2026-01-01T00:00:00+00:00"}, separators=(",", ":")) + "\n")
        fh.write(json.dumps({"tag": tag, "digest": digest, "ts": time.time(), "event": "update-done"},
                            separators=(",", ":")) + "\n")
        fh.write(json.dumps({"inflight": False, "ts": "2026-01-01T00:00:01+00:00"}, separators=(",", ":")) + "\n")
    fc = os.path.join(wd["state"], "watchdog", "fail-count")
    if os.path.exists(fc):
        os.unlink(fc)


def _run_watchdog(it_env, wd):
    it_env.track_container("dctl-it-watchdog")
    proc = docker(
        "run", "--rm", "--name", "dctl-it-watchdog", "--network", "none",
        "-v", "/var/run/docker.sock:/var/run/docker.sock",
        "-v", "%s:%s" % (wd["base"], wd["base"]),
        "-e", "DOCKERCTL_STATE_DIR=" + wd["state"],
        "-e", "DOCKERCTL_COMPOSE_DIR=" + wd["proj"],
        "-e", "DOCKERCTL_AGENT_SERVICE=wdagent",
        "-e", "DOCKERCTL_AGENT_NAME=" + STUB,
        "-e", "DOCKERCTL_PROJECT_NAME=" + WD_PROJECT,
        "-e", "DOCKERCTL_FAIL_THRESHOLD=1",
        "-e", "DOCKERCTL_START_PERIOD_S=0",
        "--entrypoint", "sh", IMAGE, os.path.join(wd["base"], "dockerctl-watchdog.sh"),
        check=False, timeout=180)
    log("watchdog rc=%s stdout:\n%s%s" % (proc.returncode, proc.stdout,
                                         ("stderr:\n" + proc.stderr[-1500:]) if proc.stderr.strip() else ""))
    events = []
    for line in proc.stdout.splitlines():
        try:
            events.append(json.loads(line)["event"])
        except (ValueError, KeyError, TypeError):
            pass
    return proc, events


def _incidents(wd):
    p = os.path.join(wd["state"], "watchdog", "incidents.jsonl")
    return [json.loads(l) for l in open(p).read().splitlines() if l.strip()] if os.path.exists(p) else []


def test_watchdog_recreates_from_last_good(it_env, wd):
    old_id = _up_unhealthy(it_env, wd)
    _last_good(wd, AGENT_V1, it_env.ids["v1"])
    proc, events = _run_watchdog(it_env, wd)
    assert proc.returncode == 0 and "recreate" in events, events
    new_id = inspect(STUB, "{{.Id}}")
    img = inspect(STUB, "{{.Config.Image}}")
    log("host: %s recreated=%s image=%s (image id == v1: %s); incidents=%s" % (
        STUB, new_id != old_id, img, inspect(STUB, "{{.Image}}") == it_env.ids["v1"],
        [i["event"] for i in _incidents(wd)]))
    assert new_id and new_id != old_id
    assert img == AGENT_V1 and inspect(STUB, "{{.Image}}") == it_env.ids["v1"]
    assert _incidents(wd)[-1]["event"] == "recreate"


def test_watchdog_no_last_good_image(it_env, wd):
    old_id = _up_unhealthy(it_env, wd)
    _last_good(wd, "dctl-it-agent:gone", "sha256:" + "0" * 64)
    proc, events = _run_watchdog(it_env, wd)
    assert proc.returncode == 0 and "no_last_good_image" in events and "recreate" not in events, events
    log("host: %s untouched=%s image=%s; incidents=%s" % (
        STUB, inspect(STUB, "{{.Id}}") == old_id, inspect(STUB, "{{.Config.Image}}"),
        [i["event"] for i in _incidents(wd)]))
    assert inspect(STUB, "{{.Id}}") == old_id
    inc = _incidents(wd)[-1]
    assert inc["event"] == "no_last_good_image" and inc["action"] == "none"
