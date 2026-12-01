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


def test_row41_seam_passthrough_guard_at_api_layer():
    # Row 41 (seam part): the executor is dumb plumbing for the network NAME —
    # the seam passes any name through verbatim and records it unchanged; it
    # is NOT the enforcement point. The operable pinning guard (the daemon-side
    # create must never carry host/bridge/default) lives at the API layer and
    # is pinned by the contract test
    # tests/contract/test_run_logs_jobs.py::test_row41_run_network_pinned_from_operable.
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


# ---- P2 fix round (items 4.3 + 6.2b): TTL bounded-wait + exec precheck ----
#
# Binding contracts added by the P2 fix spec (WP2 implements):
#   - DockerExecutor.__init__ gains clock=time.monotonic (time-source
#     injection for tests).
#   - finish_ephemeral(cid, ttl_s=None) wraps the wait in a bounded poll loop
#     against a clock deadline; runner-failure wait rc != 0 (deadline NOT
#     passed) is NEVER swallowed to exit code 0: rm still recorded and
#     ExecutorError raised; a ttl deadline expiry raises TtlExceeded with
#     attribute container_id == cid.
#   - DockerExecutor.__init__ gains membership_recheck=None (callable
#     recheck(container_name) -> None on OK, raises on deny) and
#     precheck_exec(container, argv): recheck FIRST (deny BEFORE record),
#     then records the docker-exec-shaped argv ["exec", str(container), *argv]
#     into executor.calls (pure recording, no spawn).
#   - All NEW tests use 3-tuple runner stubs (rc, stdout, stderr) per the
#     item 7.3 binding; executor._run must normalize 2- or 3-tuples in WP2.
# Repo convention: dockerctl imports INSIDE test functions (RED-first).


def make_stub_runner_3tuple():
    # 3-tuple stub (binding for NEW tests): create / wait / everything-ok.
    def runner(argv):
        cmd = argv[0] if argv else ""
        if cmd == "create":
            return (0, "cid-3t\n", "")
        if cmd == "wait":
            return (0, "0\n", "")
        return (0, "", "")

    return runner


def test_ttl_runtime_expiry_bounded_wait():
    # Item 4.3: a ttl deadline passing while the container is still running
    # must kill (rm -f recorded) and raise TtlExceeded carrying
    # .container_id — NEVER a synthesized exit code 0.
    #
    # The stub runner's wait BLOCKS on an event released by the test after
    # the expectation window, so the first wait iteration cannot complete;
    # the fake clock returns t0 on call 1 and jumps past the deadline on
    # calls 2+ — the executor's bounded wait must trip the deadline.
    import threading

    from dockerctl.executor import DockerExecutor, TtlExceeded

    release_wait = threading.Event()
    t0 = 100.0
    TTL = 2
    clock_reads = [0]

    def runner(argv):
        if argv[:1] == ["wait"]:
            release_wait.wait(5.0)  # blocks the wait iteration until released
            return (0, "0\n", "")
        if argv[:1] == ["create"]:
            return (0, "cid-ttl-bw\n", "")
        return (0, "", "")

    def fake_clock():
        clock_reads[0] += 1
        if clock_reads[0] == 1:
            return t0
        return t0 + TTL + 1.0  # jump past the deadline

    # "released by the test after the expectation window": the blocked wait
    # cannot complete before the deadline trip; the bound keeps the test
    # deadlock-free even against a partially-wired impl.
    threading.Timer(TTL + 0.5, release_wait.set).start()

    ex = DockerExecutor(
        runner=runner, argv_allowlist=["bob-the-agent"], clock=fake_clock
    )
    with pytest.raises(TtlExceeded) as ei:
        ex.run_ephemeral(
            image=IMG,
            argv=["true"],
            network="testnet",
            ttl_s=TTL,
            owner=OWNER,
            job_id="job-ttl-bw",
            wait_for_exit=True,
        )
    assert ei.value.container_id == "cid-ttl-bw"
    assert ["rm", "-f", "cid-ttl-bw"] in ex.calls


def test_ttl_not_masquerade_on_runner_failure():
    # Item 4.3 / 4.2: a wait iteration returning a runner failure (rc != 0)
    # while the deadline is NOT passed must NOT be swallowed to exit code 0:
    # ExecutorError is raised (the API maps it to 503 run_create_failed) and
    # the rm is still recorded through the seam.
    from dockerctl.executor import DockerExecutor, ExecutorError, TtlExceeded

    def runner(argv):
        if argv[:1] == ["create"]:
            return (0, "cid-wf\n", "")
        if argv[:1] == ["wait"]:
            return (125, "", "")  # runner-level failure
        return (0, "", "")

    ex = DockerExecutor(runner=runner, argv_allowlist=["bob-the-agent"])
    with pytest.raises(ExecutorError) as ei:
        ex.run_ephemeral(
            image=IMG,
            argv=["true"],
            network="testnet",
            ttl_s=600,
            owner=OWNER,
            job_id="job-ttl-wf",
            wait_for_exit=True,
        )
    # Runner failure is DISTINCT from ttl (never TtlExceeded, never exit 0).
    assert not isinstance(ei.value, TtlExceeded)
    assert ["rm", "-f", "cid-wf"] in ex.calls


def test_ttl_cap_from_config():
    # Item 4.3: DockerExecutor(ttl_cap_s=1234) configures the executor-level
    # cap: validate_ttl(1235) raises; validate_ttl(1234) passes.
    from dockerctl.executor import DockerExecutor, TtlExceeded

    ex = DockerExecutor(
        runner=make_stub_runner_3tuple(),
        argv_allowlist=["bob-the-agent"],
        ttl_cap_s=1234,
    )
    with pytest.raises(TtlExceeded):
        ex.validate_ttl(1235)
    assert ex.validate_ttl(1234) == 1234


def test_exec_precheck_records_and_rechecks():
    # Item 6.2b: precheck_exec runs the wired membership_recheck FIRST — a
    # deny raises ScopeDenied and executor.calls stays EMPTY (deny BEFORE
    # record); a passing recheck records the docker-exec-shaped argv.
    from dockerctl.executor import DockerExecutor, ScopeDenied

    def rejecting(cname):
        raise ScopeDenied("container %r left the operable networks" % (cname,))

    ex_deny = DockerExecutor(
        runner=make_stub_runner_3tuple(),
        argv_allowlist=["bob-the-agent"],
        membership_recheck=rejecting,
    )
    with pytest.raises(ScopeDenied):
        ex_deny.precheck_exec("bob-the-agent", ["ls"])
    assert ex_deny.calls == [], "denied precheck must record nothing"

    def passing(cname):
        return None

    ex_ok = DockerExecutor(
        runner=make_stub_runner_3tuple(),
        argv_allowlist=["bob-the-agent"],
        membership_recheck=passing,
    )
    ex_ok.precheck_exec("bob-the-agent", ["ls"])
    assert ex_ok.calls == [["exec", "bob-the-agent", "ls"]]


def test_exec_precheck_no_recheck_wired_still_records():
    # Item 6.2b: with no membership_recheck wired, precheck_exec still
    # records the docker-exec-shaped argv (pure recording; no raise, and the
    # actual spawn stays the supervisor's business).
    from dockerctl.executor import DockerExecutor

    ex = DockerExecutor(
        runner=make_stub_runner_3tuple(), argv_allowlist=["bob-the-agent"]
    )
    ex.precheck_exec("bob-the-agent", ["ls"])
    assert ex.calls == [["exec", "bob-the-agent", "ls"]]
