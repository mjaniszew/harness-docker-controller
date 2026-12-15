"""P3-fix RED-FIRST tests for BLOCKER 1: real-mode /v1/compose argv is
invalid \u2014 recorded argv `docker --project-directory <dir> -f <file> up`
lacks BOTH the `compose` subcommand and the `-d` detached flag
(P3-review.md blocker 1; sec2-pin.txt evidence; plan row 7 shape).

Plan row 7 pinned shape (compose project invocations):
    docker compose --project-directory <pinned> -f <pinned>/<file> up -d

RED binding (WP2):
  1. compose_cli_argv() emits the `compose` subcommand FIRST (docker is
     prepended by the API layer).
  2. up actions carry `up -d` (detached); non-up actions keep the bare
     action token.
  3. api_compose_confirm real-mode base_job_argv equals
     ["docker", "compose", "--project-directory", <pinned>, "-f",
     <pinned>/<file>, "up", "-d"] \u2014 asserted through the recorded-argv
     seam (DOCKERCTL_COMPOSE_CALLS) exactly like the review's probe.

Repo convention: dockerctl imports INSIDE test functions (RED-first).
"""

import json
import os
import pathlib
import sys
import tempfile
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

PINNED_DIR = "/host/opt/data/projects/bob-the-agent"


def test_blocker1_compose_cli_argv_carries_compose_subcommand():
    """RED: compose_cli_argv('up') must START with the `compose`
    subcommand (docker is prepended by the API layer) and up MUST be
    detached (`up`, `-d`) per plan row 7."""
    from dockerctl.compose_scope import compose_cli_argv

    argv = compose_cli_argv(
        action="up", compose_file="compose.yaml", pinned_dir=PINNED_DIR,
    )
    assert argv[0] == "compose", "docker compose subcommand missing: %r" % (argv,)
    assert "--project-directory" in argv and PINNED_DIR in argv
    assert argv[-2:] == ["up", "-d"], "up must be detached: %r" % (argv,)


def test_blocker1_argv_non_up_unaffected():
    """The other pinned actions keep the single action token (no -d)."""
    from dockerctl.compose_scope import compose_cli_argv

    for action in ("build", "down", "restart", "logs"):
        argv = compose_cli_argv(
            action=action, compose_file="compose.yaml", pinned_dir=PINNED_DIR,
        )
        assert argv[0] == "compose", (action, argv)
        assert action in argv
        assert "-d" not in argv, (action, argv)
    # pull still maps onto the detached up's --pull pair
    argv = compose_cli_argv(
        action="up", compose_file="compose.yaml", pinned_dir=PINNED_DIR,
        pull=True,
    )
    assert argv[-4:] == ["up", "-d", "--pull", "always"], argv


from tests.fakes import RecordingSupervisorFactory as _RecordingSup  # noqa: E402


def _make_api(tmp, executor=None, contract=False, sup=None):
    from dockerctl.api import Api
    from dockerctl.config import ArgvRules
    from dockerctl.jobs import JobRegistry

    cfg = SimpleNamespace(
        server=SimpleNamespace(state_dir=str(tmp)),
        networks=SimpleNamespace(operable=("testnet",)),
        limits=SimpleNamespace(
            ring_buffer_bytes=16, total_buffered_bytes=32, follow_timeout_s=30,
            logs_tail_default=200, logs_tail_max=1000, exec_start_per_min=30,
            concurrent_execs=4, control_ops_per_min=60,
            run_default_ttl_s=600, run_ttl_cap_s=3600,
            compose_ops_per_min=1000000,
        ),
        containers={},
        compose=SimpleNamespace(
            pinned_project_dir=str(tmp), compose_files=["compose.yaml"],
        ),
        images=SimpleNamespace(allow=["bob-the-agent"]),  # task 07: service images checked
    )
    return Api(
        cfg,
        SimpleNamespace(check_target_operable=lambda n: (True, {"testnet"})),
        SimpleNamespace(log=lambda *a, **k: None),
        JobRegistry(),
        supervisor_factory=sup if sup is not None else _RecordingSup(),
        limiter=None,
        executor=executor,
        contract=contract,
        argv_rules=ArgvRules(prefix=["true", "echo", "sleep", "ls", "cat"])  # task 07: default-deny,
    )


def _ctx(body, path="/v1/compose"):
    return SimpleNamespace(
        path=path, method="POST", headers={}, peer_ip="172.18.0.5",
        query={}, body=json.dumps(body).encode("utf-8"),
    )


def test_blocker1_real_mode_recorded_argv_full_shape():
    """The real-mode compose job argv must be the full row-7 shape
    `docker compose --project-directory <pinned> -f <pinned>/compose.yaml
    up -d`. Task 08 (RV-19): asserted on the argv handed to an injected
    recording supervisor (no real docker spawn; no env-var probe file)."""
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="dctl-fix-b1-"))
    (tmp / "compose.yaml").write_text(
        "services:\n  agent:\n    image: bob-the-agent:1.0.3\n"
        "    networks: [testnet]\nnetworks:\n  testnet: {external: true}\n"
    )
    sup = _RecordingSup()
    api = _make_api(tmp, executor=None, contract=False, sup=sup)
    # task 07: up is digest-gated; pre-approve the current model (host side)
    from dockerctl.compose_scope import model_digest
    api._store_approved_digest(model_digest(api._compose_model(str(tmp), "compose.yaml")))
    resp = api.serve(_ctx({"action": "up"}), {}, "ident:b1")
    assert resp.status == 202, (resp.status, resp.json)
    assert sup.calls, "no compose argv recorded"
    expected = [
        "docker", "compose",
        "--project-directory", str(tmp),
        "-f", str(tmp / "compose.yaml"),
        "up", "-d",
    ]
    assert sup.calls[-1] == expected, "argv %r != row-7 shape %r" % (sup.calls[-1], expected)
