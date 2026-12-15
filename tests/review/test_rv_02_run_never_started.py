"""RV-02: /v1/run creates the container but never starts it.

Correct behaviour: run_ephemeral records ``start <cid>`` (or uses
``run -d``) before ``wait``.
"""

import pytest

XF = pytest.mark.xfail(
    strict=True,
    reason="RV-02: run container created but never started -> docs/tasks/02-run-ephemeral-fix.md",
)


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


@XF
def test_sync_run_starts_container_before_wait():
    ex = _executor()
    _run(ex, wait=True)
    assert _started_before_wait(ex.calls), "no start/run -d before wait: %r" % (ex.calls,)


@XF
def test_async_run_starts_container_before_returning():
    ex = _executor()
    _run(ex, wait=False)
    verbs = [c[0] for c in ex.calls]
    assert "start" in verbs or any(c[0] == "run" and "-d" in c for c in ex.calls), (
        "async run returned without starting the container: %r" % (ex.calls,))
