"""RV-14: ``/v1/logs?follow=1`` stalls once the tail window is full and takes
no rate-limit bucket.

Correct behaviour: lines logged after the window is full are still emitted;
each logs request is charged against the control bucket.
"""

import pytest

from _rv_helpers import call, ctx, make_api


NAME = "bob-the-agent"


class SlidingLogs:
    """``docker logs --tail N`` over a container that writes one new line per
    poll: always exactly N lines, the window slides forward."""

    def __init__(self):
        self.polls = 0
        self.calls = []

    def logs_argv(self, container, tail, *a, **k):
        return ["logs", "--tail", str(int(tail)), str(container)]

    def run(self, argv, *a, **k):
        self.calls.append(list(argv))
        tail = int(argv[argv.index("--tail") + 1]) if "--tail" in argv else 3
        start = self.polls
        self.polls += 1
        return (0, "".join("line-%d\n" % i for i in range(start, start + tail)), "")

    def precheck_exec(self, *a, **k):
        pass


class CountingLimiter:
    def __init__(self):
        self.control = 0

    def acquire_control(self, identity):
        self.control += 1

    def __getattr__(self, name):
        if name.startswith("acquire"):
            return lambda *a, **k: None
        raise AttributeError(name)


def test_follow_emits_lines_after_window_full(tmp_path):
    # task 06: follow polls at most every 0.5 s (bounded spawns), so the
    # window must fit >= 2 polls (was 0.4 s in the original RED test)
    ex = SlidingLogs()
    api = make_api(tmp_path, executor=ex, follow_timeout_s=1.6)
    status, _body, resp = call(api, ctx("/v1/logs", method="GET",
                                        query={"container": NAME, "tail": "3", "follow": "1"}))
    assert status == 200
    raw = resp.raw or ""
    assert "line-3" in raw and "line-4" in raw, raw
    datas = [l for l in raw.splitlines() if '"chunk"' in l]
    assert len(datas) == len(set(datas)), "duplicate lines re-emitted: %r" % raw
    assert len(ex.calls) <= int(1.6 / 0.5) + 2, "logs spawned %d times" % len(ex.calls)


def test_logs_charges_control_bucket(tmp_path):
    limiter = CountingLimiter()
    api = make_api(tmp_path, executor=SlidingLogs(), limiter=limiter)
    status, body, _ = call(api, ctx("/v1/logs", method="GET",
                                    query={"container": NAME, "tail": "3"}))
    assert status == 200, body
    assert limiter.control >= 1, "GET /v1/logs consumed no rate-limit bucket"


def test_since_is_passed_to_docker_logs(tmp_path):
    ex = SlidingLogs()
    api = make_api(tmp_path, executor=ex)
    status, body, _ = call(api, ctx("/v1/logs", method="GET",
                                    query={"container": NAME, "tail": "3", "since": "120"}))
    assert status == 200, body
    argv = ex.calls[-1]
    assert "--since" in argv and argv[argv.index("--since") + 1] == "120s", argv
    status, body, _ = call(api, ctx("/v1/logs", method="GET",
                                    query={"container": NAME, "since": "yesterday; rm"}))
    assert status == 400, body
