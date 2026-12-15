"""5. GET /v1/logs tail of a ticking container (dctl-it-target)."""

import re

import pytest

from itlib import ENABLED, SKIP_REASON, TARGET, log

pytestmark = [pytest.mark.integration, pytest.mark.skipif(not ENABLED, reason=SKIP_REASON)]


def test_logs_tail(it_env):
    r = it_env.agent("""
time.sleep(2)
a = c.logs(%r, tail=3)
time.sleep(2.5)
b = c.logs(%r, tail=3)
emit({"a": res(a), "b": res(b)})
""" % (TARGET, TARGET))
    a, b = r["a"], r["b"]
    la = a["body"].get("lines") if isinstance(a["body"], dict) else None
    lb = b["body"].get("lines") if isinstance(b["body"], dict) else None
    log("agent: GET /v1/logs?container=%s&tail=3 -> %s %s; 2.5 s later -> %s %s" % (
        TARGET, a["status"], la, b["status"], lb))
    assert a["status"] == 200 and b["status"] == 200
    assert la and lb and len(la) <= 3 and len(lb) <= 3
    assert all(re.fullmatch(r"tick \d+", str(x).strip()) for x in la + lb), (la, lb)
    last = lambda lines: int(str(lines[-1]).split()[1])  # noqa: E731
    assert last(lb) > last(la), "the tail must advance while the container ticks"
