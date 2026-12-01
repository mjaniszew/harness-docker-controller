# P2R2 WP1 RED-first tests (review M4 PARTIAL remainder + NEW-ISSUE #6 nit):
# real-mode TTL bound.
#
# Defect pinned RED: executor.py:93 _run calls the runner with NO timeout ->
# the real runner's fixed 30 s timeout kills real runs at ~30 s regardless
# of ttl (ttl > 30 unreachable; ttl < 30 only ~30 s granularity), and
# finish_ephemeral makes ONE blocking `docker wait` call although its
# docstring (executor.py:184-192) promises a per-iteration bounded poll.
#
# Binding contracts pinned here (WP2 implements in dockerctl.executor):
#   - DockerExecutor._run(argv, timeout_s=None) gains an optional timeout;
#     None = unbounded. The runner is invoked as
#     self._runner(argv, timeout_s) with an explicit KEYWORD only when a
#     timeout was requested, plain positional argv only when unbounded —
#     real_docker_runner keeps its (argv, timeout_s=30) signature and
#     existing 2-tuple/3-tuple stub call sites keep working unchanged.
#   - DockerExecutor.__init__ gains runner_max_slice_s (default 5): the
#     per-iteration wait timeout is min(remaining_ttl, runner_max_slice_s).
#   - finish_ephemeral implements the docstring's loop truthfully:
#     iteration k calls the wait with its OWN short bounded slice; between
#     iterations the deadline is re-checked; remaining <= 0 ->
#     _ttl_expired() (rm -f + TtlExceeded carrying container_id — existing
#     semantics preserved). Distinguish slice-timeout from genuine failure
#     by CLOCK, not stderr text: after any rc != 0, if the iteration
#     timeout budget was exceeded (iteration wall time >= budget), LOOP and
#     retry the wait; only a genuine non-timeout rc != 0 raises
#     ExecutorError (never an exit-0 masquerade). A runner EXCEPTION
#     (TimeoutExpired/OSError) is treated like a slice: bounded retry until
#     the deadline. wait_and_remove keeps the same return contract.
#
# Runner stubs return 3-tuples (rc, stdout, stderr) per the binding.
# Repo convention: dockerctl imports INSIDE test functions (RED-first).

import threading
import time

import pytest


def test_real_runner_gets_per_iteration_deadline():
    # M4 remainder (seam pin): the executor must hand every bounded wait
    # iteration an explicit timeout_s=... kwarg. Stub runner(argv,
    # timeout_s=None) records how it was called; with a blocked wait, a
    # ttl deadline and a fake clock that jumps past the deadline
    # mid-flight, the recorded per-iteration wait timeout values are
    # NONEMPTY and each <= 5.0 (bounded slices — never today's unbounded
    # positional-only invocation, which records None). Unbounded calls
    # (rm) stay plain positional argv.
    gate = threading.Event()
    recorded = []

    def runner(argv, timeout_s=None):
        recorded.append((list(argv), timeout_s))
        if argv[:1] == ["wait"]:
            gate.wait(5.0)
            return (0, "0\n", "")
        return (0, "", "")

    def fake_clock():
        # before the gate: t0; after the gate: past the t0 + 30 deadline
        return 1000.0 + (31.0 if gate.is_set() else 0.0)

    threading.Timer(0.3, gate.set).start()

    from dockerctl.executor import DockerExecutor

    ex = DockerExecutor(runner=runner, argv_allowlist=["img"], clock=fake_clock)
    try:
        ex.finish_ephemeral("cid-bound", ttl_s=30)
    except Exception:
        pass  # the terminal outcome (TtlExceeded) is pinned separately

    wait_timeouts = [t for (argv, t) in recorded if argv[:1] == ["wait"]]
    assert wait_timeouts, recorded
    assert all(t is not None and t <= 5.0 for t in wait_timeouts), wait_timeouts
    assert ["wait", "cid-bound"] in ex.calls


def test_ttl_15s_survives_five_second_slices():
    # M4 remainder: LOOP-AND-RETRY on slice timeouts (instead of today's
    # immediate ExecutorError). The first 2 wait calls block 0.2 s and
    # return the runner's rc=125 TimeoutExpired shape (simulating slice
    # overruns); the 3rd returns (0, "7\n"). finish_ephemeral must LOOP (3
    # wait calls recorded), return 7, record ["rm", "-f", cid] through the
    # seam and raise NOTHING. Under the binding clock rule a slice overrun
    # is detected when the iteration wall time reaches the iteration
    # timeout budget, so the budget is squeezed via runner_max_slice_s
    # (0.15 < the simulated 0.2 s overruns); the DEFAULT 5 s slice cap
    # stays pinned by test_real_runner_gets_per_iteration_deadline.
    from dockerctl.executor import DockerExecutor

    wait_calls = []
    state = {"n": 0}

    def runner(argv, timeout_s=None):
        if argv[:1] == ["wait"]:
            wait_calls.append(list(argv))
            state["n"] += 1
            if state["n"] <= 2:
                time.sleep(0.2)
                return (125, "", "docker CLI execution failed: TimeoutExpired: ...")
            return (0, "7\n", "")
        return (0, "", "")

    ex = DockerExecutor(
        runner=runner, argv_allowlist=["img"], runner_max_slice_s=0.15
    )
    code = ex.finish_ephemeral("cid-slices", ttl_s=15)
    assert code == 7, code
    assert ["rm", "-f", "cid-slices"] in ex.calls
    assert len(wait_calls) == 3, ex.calls


def test_ttl_expiry_still_raises_with_container_id():
    # Old contract kept on the NEW slice loop (deliberate non-copy sibling
    # of test_executor.py::test_ttl_runtime_expiry_bounded_wait): deadline
    # tripped before any SUCCESSFUL wait — blocked wait + fake clock jump —
    # -> TtlExceeded carrying .container_id with rm -f recorded. (Expected
    # already green on unmodified code: it guards the contract WP2's loop
    # must preserve.)
    from dockerctl.executor import DockerExecutor, TtlExceeded

    gate = threading.Event()
    TTL = 2

    def runner(argv):
        if argv[:1] == ["wait"]:
            gate.wait(5.0)  # blocked-forever shape (bounded for the test)
            return (0, "0\n", "")
        return (0, "", "")

    def fake_clock():
        return 100.0 + (TTL + 1.0 if gate.is_set() else 0.0)

    threading.Timer(0.4, gate.set).start()
    ex = DockerExecutor(runner=runner, argv_allowlist=["img"], clock=fake_clock)
    with pytest.raises(TtlExceeded) as ei:
        ex.finish_ephemeral("cid-ttl-real", ttl_s=TTL)
    assert ei.value.container_id == "cid-ttl-real"
    assert ["rm", "-f", "cid-ttl-real"] in ex.calls


def test_genuine_wait_failure_still_executor_error():
    # Guard (expected already green — reported as such): a fast genuine
    # wait failure (rc=1, no iteration-timeout overrun, deadline far) must
    # keep raising ExecutorError — never an exit-0 masquerade — with rm -f
    # still recorded through the seam.
    from dockerctl.executor import DockerExecutor, ExecutorError, TtlExceeded

    def runner(argv):
        if argv[:1] == ["wait"]:
            return (1, "", "boom")
        return (0, "", "")

    ex = DockerExecutor(runner=runner, argv_allowlist=["img"])
    with pytest.raises(ExecutorError) as ei:
        ex.finish_ephemeral("cid-genfail", ttl_s=600)
    assert not isinstance(ei.value, TtlExceeded)
    assert ["rm", "-f", "cid-genfail"] in ex.calls
