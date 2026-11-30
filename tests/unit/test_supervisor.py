# WP1 RED tests: plan §6 P2 matrix rows 12-14 (job supervisor, no docker).
#
# Binding contract pinned here (WP2 implements in dockerctl.jobs):
#   - dockerctl.jobs.JobSupervisor(argv, timeout_s, ring_out, ring_err,
#     on_exit=None)
#       .start() -> handle exposing:
#           .state            "running" | "exited"
#           .exit_code        None until terminal, int afterwards
#           .wait_terminal(timeout) -> True (reached terminal) / False
#           .popen            the subprocess.Popen the supervisor owns
#                             (started in-process, so .poll() reflects the
#                             reaped exit code)
#   - timeout: the supervisor kills at timeout_s; the terminal exit code is
#     124 (the timeout convention, as GNU timeout).
#   - stdout/stderr are captured into the two RingBuffer streams separately.
#
# Uses short-lived `sys.executable -c ...` subprocesses only.

import sys
import time

import pytest


def _rings():
    from dockerctl.jobs import RingBuffer

    return RingBuffer(65536), RingBuffer(65536)


def test_row12_supervisor_timeout_kill_exit124():
    # Row 12: sleep-10 child with timeout_s=1 must be killed at the timeout;
    # terminal state "exited" with exit_code == 124; the process is actually
    # reaped (popen.poll() returns the cached 124, not None) promptly.
    from dockerctl.jobs import JobSupervisor

    ring_out, ring_err = _rings()
    sup = JobSupervisor(
        [sys.executable, "-c", "import time; time.sleep(10)"],
        1,
        ring_out,
        ring_err,
    )
    handle = sup.start()
    t0 = time.monotonic()
    reached = handle.wait_terminal(3.0)
    elapsed = time.monotonic() - t0

    assert reached is True
    assert handle.state == "exited"
    assert handle.exit_code == 124
    # Actually reaped by this process: poll() yields the exit code.
    assert handle.popen is not None
    assert handle.popen.poll() == 124
    # Kill happens AT the timeout (~1 s), not at 10 s.
    assert elapsed < 1.6


def test_row13_supervisor_exit_code_capture():
    # Row 13: child exit code 7 must surface in the terminal state.
    from dockerctl.jobs import JobSupervisor

    ring_out, ring_err = _rings()
    sup = JobSupervisor(
        [sys.executable, "-c", "import sys; sys.exit(7)"],
        30,
        ring_out,
        ring_err,
    )
    handle = sup.start()
    assert handle.wait_terminal(10.0) is True
    assert handle.state == "exited"
    assert handle.exit_code == 7
    assert handle.popen.poll() == 7


def test_row14_supervisor_stderr_split():
    # Row 14: end-to-end stdout/stderr split — the stdout ring contains only
    # "O", the stderr ring only "E".
    from dockerctl.jobs import JobSupervisor

    ring_out, ring_err = _rings()
    sup = JobSupervisor(
        [
            sys.executable,
            "-c",
            "import sys; sys.stdout.write('O'); sys.stdout.flush(); sys.stderr.write('E')",
        ],
        10,
        ring_out,
        ring_err,
    )
    handle = sup.start()
    assert handle.wait_terminal(10.0) is True
    assert handle.exit_code == 0
    assert b"".join(ring_out.read_from(0)) == b"O"
    assert b"".join(ring_err.read_from(0)) == b"E"
