"""RV-02: /v1/run creates the container but never starts it.

Correct behaviour: run_ephemeral records ``start <cid>`` (or uses
``run -d``) before ``wait``.
"""

import pytest



def _executor():
    from dockerctl.executor import DockerExecutor

    def runner(argv, timeout_s=None):
        if argv[:1] == ["create"]:
            return (0, "cid-rv02\n", "")
        if argv[:1] == ["run"]:
            return (0, "cid-rv02\n", "")
        if argv[:1] == ["wait"]:
            return (0, "0\n", "")
        return (0, "", "")

    return DockerExecutor(runner=runner, argv_allowlist=["bob-the-agent"])


def _run(ex, wait):
    return ex.run_ephemeral(image="bob-the-agent:1.0.4", argv=["true"], network="testnet",
                            ttl_s=60, owner="dockerctl", job_id="ab" * 16,
                            wait_for_exit=wait)


def _started_before_wait(calls):
    verbs = [c[0] for c in calls]
    assert "wait" in verbs, calls
    w = verbs.index("wait")
    for i, c in enumerate(calls[:w]):
        if c[0] == "start" and "cid-rv02" in c:
            return True
        if c[0] == "run" and "-d" in c:
            return True
    return False


def test_sync_run_starts_container_before_wait():
    ex = _executor()
    _run(ex, wait=True)
    assert _started_before_wait(ex.calls), "no start/run -d before wait: %r" % (ex.calls,)


def test_async_run_starts_container_before_returning():
    ex = _executor()
    _run(ex, wait=False)
    verbs = [c[0] for c in ex.calls]
    assert "start" in verbs or any(c[0] == "run" and "-d" in c for c in ex.calls), (
        "async run returned without starting the container: %r" % (ex.calls,))


# ---- task 02 DoD: full lifecycle through the executor seam ----

STARTED = "2026-12-15T10:00:00.123Z"
NEVER = "0001-01-01T00:00:00Z"


def _lifecycle_executor(start_rc=0, exit_code=0, started_at=STARTED, wait_forever=False):
    from dockerctl.executor import DockerExecutor

    def runner(argv, timeout_s=None):
        verb = argv[0]
        if verb == "create":
            return (0, "cid-rv02\n", "")
        if verb == "start":
            return (start_rc, "" if start_rc == 0 else "", "start boom" if start_rc else "")
        if verb == "wait":
            if wait_forever:
                return (125, "", "runner exception: timeout")
            return (0, "%d\n" % exit_code, "")
        if verb == "inspect":
            return (0, started_at + "\n", "")
        if verb == "logs":
            return (0, "out-line\n", "err-line\n")
        return (0, "", "")

    return DockerExecutor(runner=runner, argv_allowlist=["bob-the-agent"])


def _order(calls, *verbs):
    seen = [c[0] for c in calls]
    idx = []
    for v in verbs:
        assert v in seen, (v, calls)
        idx.append(seen.index(v))
    return idx == sorted(idx)


def test_lifecycle_order_create_start_wait_inspect_logs_rm():
    ex = _lifecycle_executor()
    _run(ex, wait=True)
    assert _order(ex.calls, "create", "start", "wait", "inspect", "logs", "rm"), ex.calls


def test_start_failure_removes_and_raises_run_start_failed():
    from dockerctl.executor import RunStartFailed

    ex = _lifecycle_executor(start_rc=1)
    with pytest.raises(RunStartFailed):
        _run(ex, wait=True)
    verbs = [c[0] for c in ex.calls]
    assert "rm" in verbs and "wait" not in verbs, ex.calls


def test_never_started_container_is_an_error_not_exit_0():
    from dockerctl.executor import ExecutorError

    ex = _lifecycle_executor(started_at=NEVER)
    with pytest.raises(ExecutorError):
        ex.finish_ephemeral("cid-rv02", ttl_s=60)
    assert ["rm", "-f", "cid-rv02"] in ex.calls


def test_nonzero_exit_and_output_reported():
    ex = _lifecycle_executor(exit_code=3)
    got = []
    code = ex.finish_ephemeral("cid-rv02", ttl_s=60, on_output=lambda o, e: got.append((o, e)))
    assert code == 3
    assert got == [("out-line\n", "err-line\n")]


def test_ttl_expiry_captures_logs_before_rm():
    from dockerctl.executor import DockerExecutor, TtlExceeded

    t = [0.0]

    def runner(argv, timeout_s=None):
        if argv[0] == "wait":
            t[0] += 100.0
            return (125, "", "runner exception: timeout")
        if argv[0] == "logs":
            return (0, "partial\n", "")
        return (0, "", "")

    ex = DockerExecutor(runner=runner, argv_allowlist=["bob-the-agent"], clock=lambda: t[0])
    got = []
    with pytest.raises(TtlExceeded):
        ex.finish_ephemeral("cid-ttl", ttl_s=10, on_output=lambda o, e: got.append(o))
    verbs = [c[0] for c in ex.calls]
    assert got == ["partial\n"]
    assert verbs.index("logs") < verbs.index("rm"), ex.calls
