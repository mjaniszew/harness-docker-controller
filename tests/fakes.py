"""Test-only fakes (task 08, RV-19/RV-20).

Nothing in here may be imported by production code under dockerctl/.
"""

from types import SimpleNamespace


class RecordingSupervisorFactory:
    """supervisor_factory stand-in that NEVER spawns: it records the argv a
    real job would run, and the job stays 'running' (no exit callback)."""

    def __init__(self):
        self.calls = []

    def __call__(self, argv, timeout_s, ring_out, ring_err, on_exit=None,
                 job_id=None, stdin_payload=None):
        self.calls.append(list(argv))
        sup = SimpleNamespace(cancel=lambda: None)
        sup.start = lambda: SimpleNamespace(
            exit_code=None, duration_ms=None, bytes_out=0, bytes_err=0,
            buffers_lost=False, wait_terminal=lambda t=None: None)
        return sup
