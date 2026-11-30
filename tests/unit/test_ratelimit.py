# WP1 RED tests: plan §6 P2 matrix rows 9-11 (exec limiter).
#
# Binding contract pinned here (WP2 implements in dockerctl.middleware):
#   - dockerctl.middleware.RateLimiter(exec_start_per_min=30,
#       concurrent_execs=4, control_ops_per_min=60, clock=time.monotonic)
#       clock is an injectable zero-arg callable returning float seconds.
#   - acquire_start(identity): None while the 30/min burst bucket has room;
#       raises RateLimited (carrying a numeric positive `.retry_after_s`)
#       for the 31st start within the window.
#   - acquire_concurrency(identity) / release_concurrency(identity): cap the
#       number of simultaneous slots (4) INDEPENDENTLY of the burst bucket.
#
# Repo convention: dockerctl imports INSIDE test functions (RED-first).

import pytest

IDENT = "config:deadbeef"


def make_clock():
    now = [0.0]
    return (lambda: now[0]), now


def make_limiter(**over):
    from dockerctl.middleware import RateLimiter

    clock, now = make_clock()
    kwargs = {
        "exec_start_per_min": 30,
        "concurrent_execs": 4,
        "control_ops_per_min": 60,
        "clock": clock,
    }
    kwargs.update(over)
    return RateLimiter(**kwargs), now


def test_row9_limiter_burst_then_throttle():
    # Row 9: 30 acquire_start(identity) succeed; the 31st within the window
    # raises RateLimited carrying a numeric positive retry_after_s.
    from dockerctl.middleware import RateLimited

    limiter, _now = make_limiter()
    for _ in range(30):
        limiter.acquire_start(IDENT)
    with pytest.raises(RateLimited) as excinfo:
        limiter.acquire_start(IDENT)
    retry = getattr(excinfo.value, "retry_after_s", None)
    assert retry is not None
    assert isinstance(retry, (int, float)) and not isinstance(retry, bool)
    assert retry > 0


def test_row10_limiter_refills_over_time():
    # Row 10: after the injected clock advances past the 60 s window the
    # previously-throttled 31st acquire_start succeeds.
    limiter, now = make_limiter()
    from dockerctl.middleware import RateLimited

    for _ in range(30):
        limiter.acquire_start(IDENT)
    with pytest.raises(RateLimited):
        limiter.acquire_start(IDENT)
    now[0] += 61.0
    limiter.acquire_start(IDENT)  # no raise == refilled


def test_row11_limiter_concurrency_cap():
    # Row 11: acquire_concurrency succeeds 4 times; the 5th raises
    # RateLimited; release_concurrency frees the slot so a 5th succeeds
    # after release.
    limiter, _now = make_limiter()
    from dockerctl.middleware import RateLimited

    for _ in range(4):
        limiter.acquire_concurrency(IDENT)
    with pytest.raises(RateLimited):
        limiter.acquire_concurrency(IDENT)
    limiter.release_concurrency(IDENT)
    limiter.acquire_concurrency(IDENT)  # no raise == slot freed


def test_limits_enforced_independently():
    # The two limits are enforced INDEPENDENTLY: holding all 4 concurrency
    # slots consumes none of the 30/min burst budget.
    limiter, _now = make_limiter()
    from dockerctl.middleware import RateLimited

    for _ in range(4):
        limiter.acquire_concurrency(IDENT)
    with pytest.raises(RateLimited):
        limiter.acquire_concurrency(IDENT)
    for _ in range(30):
        limiter.acquire_start(IDENT)
    with pytest.raises(RateLimited):
        limiter.acquire_start(IDENT)
