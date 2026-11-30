# WP1 RED tests: plan §6 P2 matrix rows 24-29 + 41 (DockerExecutor unit
# surface = executor over a stub runner with argv recording; NO separate
# FakeExecutor class required).
#
# Binding contract pinned here (WP2 implements in dockerctl.executor):
#   - dockerctl.executor.DockerExecutor(runner=None, argv_allowlist=None)
#       runner: optional callable argv-list -> (rc, stdout); when None the
#           real docker CLI runner is used (the runner itself prepends the
#           "docker" binary).
#       argv_allowlist: image allowlist (deny raises ImageNotAllowed).
#   - Every docker argv the executor WOULD call is recorded into
#     `executor.calls` (list of argv lists) BEFORE delegating to the runner.
#     Recorded argvs do NOT carry the leading "docker" program token: the
#     entries are the docker subcommand argvs themselves (create / start /
#     inspect / rm / ...), the same shape the runner receives.
#   - dockerctl.executor.ImageNotAllowed / TtlExceeded / ScopeDenied
#     (ScopeDenied exists for the API layer's import surface).
#   - run_ephemeral(*, image, argv, network, ttl_s, owner, job_id)
#       -> (container_id, job_id); labels generated as
#       --label dockerctl.owner=<owner> --label dockerctl.job_id=<job_id>.
#   - TTL cap 3600 is enforced by the executor itself -> TtlExceeded.
#   - Ephemeral jobs are `docker rm -f <cid>`'d after they end (epilogue).
#
# Row 29 (run_counts_against_concurrency): deliberately NOT asserted here —
# the executor is limiter-free (no acquire method of its own); the caller/API
# wires the limiter slot and the cap is asserted contract-side
# (tests/contract/test_run_logs_jobs.py::test_zz_concurrency_cap_shared_run_exec).

import json

import pytest

OWNER = "dockerctl"
IMG = "bob-the-agent:1.0.4"


def make_stub_runner():
    def runner(argv):
        cmd = argv[0] if argv else ""
        if cmd == "create":
            return (0, "cid-1234\n")
        if cmd == "wait":
            return (0, "0\n")
        if cmd == "inspect":
            return (0, json.dumps([{"State": {"Status": "exited", "ExitCode": 0}}]))
        # start / rm / kill / logs / anything else: success, empty output
        return (0, "")

    return runner


def make_executor(allow=("bob-the-agent",)):
    from dockerctl.executor import DockerExecutor

    ex = DockerExecutor(runner=make_stub_runner(), argv_allowlist=list(allow))
    return ex


def flag_value(argv, flag):
    idx = argv.index(flag)
    return argv[idx + 1]


def test_row24_run_image_allowlist():
    # Row 24: run_ephemeral(image="evil/img", ...) raises ImageNotAllowed and
    # records ZERO calls (no docker spawn on deny).
    from dockerctl.executor import ImageNotAllowed

    ex = make_executor()
    with pytest.raises(ImageNotAllowed):
        ex.run_ephemeral(
            image="evil/img",
            argv=["true"],
            network="testnet",
            ttl_s=600,
            owner=OWNER,
            job_id="job-row24",
        )
    assert ex.calls == []


def test_row25_run_bare_latest_rejected():
    # Row 25: bare :latest tag on an otherwise allowlisted image is rejected
    # (an explicit immutable tag is required for /v1/run).
    from dockerctl.executor import ImageNotAllowed

    ex = make_executor()
    with pytest.raises(ImageNotAllowed):
        ex.run_ephemeral(
            image="bob-the-agent:latest",
            argv=["true"],
            network="testnet",
            ttl_s=600,
            owner=OWNER,
            job_id="job-row25",
        )
    assert ex.calls == []


def test_row26_run_returns_container_and_job():
    # Row 26: the create-equivalent argv carries --network testnet and both
    # labels generated from owner/job_id; returns (container_id, job_id).
    ex = make_executor()
    container_id, job_id = ex.run_ephemeral(
        image=IMG,
        argv=["true"],
        network="testnet",
        ttl_s=600,
        owner=OWNER,
        job_id="job-unit-26",
    )

    assert isinstance(container_id, str) and container_id
    assert isinstance(job_id, str) and job_id

    creates = [argv for argv in ex.calls if argv[:1] == ["create"]]
    assert creates, "no docker create call recorded: %r" % (ex.calls,)
    create = creates[0]
    assert flag_value(create, "--network") == "testnet"
    # Collect ALL label pairs (--label carries "name=value").
    pairs = {}
    for i, tok in enumerate(create):
        if tok == "--label" and i + 1 < len(create):
            k, _, v = create[i + 1].partition("=")
            pairs[k] = v
    assert pairs.get("dockerctl.owner") == OWNER
    assert pairs.get("dockerctl.job_id") == "job-unit-26"


def test_row27_run_ttl_cap():
    # Row 27: ttl_s=9999 exceeds the executor's own 3600 cap -> TtlExceeded.
    from dockerctl.executor import TtlExceeded

    ex = make_executor()
    with pytest.raises(TtlExceeded):
        ex.run_ephemeral(
            image=IMG,
            argv=["true"],
            network="testnet",
            ttl_s=9999,
            owner=OWNER,
            job_id="job-unit-27",
        )


def test_row28_run_auto_removed_on_exit():
    # Row 28: after the ephemeral job ends, the executor records
    # ["rm", "-f", "<cid>"] as the epilogue. Works for both sync and async
    # lifecycle designs: poll executor.calls for the epilogue entry.
    import time as _time

    ex = make_executor()
    container_id, _job_id = ex.run_ephemeral(
        image=IMG,
        argv=["true"],
        network="testnet",
        ttl_s=600,
        owner=OWNER,
        job_id="job-unit-28",
    )
    assert container_id == "cid-1234"

    deadline = _time.monotonic() + 3.0
    epilogue = None
    while _time.monotonic() < deadline:
        epilogue = [argv for argv in ex.calls if argv[:1] == ["rm"]]
        if epilogue:
            break
        _time.sleep(0.05)
    assert epilogue, "no docker rm epilogue recorded: %r" % (ex.calls,)
    assert ["rm", "-f", "cid-1234"] in epilogue
    # No removal for anything else.
    assert all(argv == ["rm", "-f", "cid-1234"] for argv in epilogue)


def test_row41_run_network_passthrough_verbatim():
    # Row 41 (unit part): the executor is dumb plumbing for the network NAME
    # — it passes network through verbatim (the operable pinning lives in the
    # API validation layer, NOT here); even a caller wiring network="host"
    # gets the name recorded unchanged, with nothing spawned beyond the
    # standard lifecycle calls.
    ex = make_executor()
    ex.run_ephemeral(
        image=IMG,
        argv=["true"],
        network="host",
        ttl_s=600,
        owner=OWNER,
        job_id="job-unit-41",
    )
    creates = [argv for argv in ex.calls if argv[:1] == ["create"]]
    assert creates, "no docker create call recorded: %r" % (ex.calls,)
    assert "--network" in creates[0]
    assert flag_value(creates[0], "--network") == "host"


def test_scope_denied_import_surface():
    # ScopeDenied must exist as the import surface for the API layer (the
    # executor itself is dumb plumbing; no raise site pinned at unit level).
    from dockerctl.executor import ScopeDenied  # noqa: F401
