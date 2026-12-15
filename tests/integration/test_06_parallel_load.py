"""6. Parallel load against the [limits] the session ini sets small
(concurrent_execs = 2, exec_start_per_min = 6, max_streams = 2).

Runs with the SECOND agent token (/run/secrets/dockerctl-b): rate buckets are
per identity, so this test cannot starve the other tests' identity.
- 10 concurrent POST /v1/exec (sleep 3 in dctl-it-target) -> at most 2
  accepted, the rest 429 rate_limited.
- 4 concurrent GET /v1/logs?follow=1 (each held open up to follow_timeout_s
  = 6 s) -> at most 2 streams served, the rest 429 too_many_streams.
"""

import pytest

from itlib import ENABLED, SKIP_REASON, TARGET, log

pytestmark = [pytest.mark.integration, pytest.mark.skipif(not ENABLED, reason=SKIP_REASON)]

_PARALLEL = r'''
import threading
cb = client("/run/secrets/dockerctl-b", max_retries=0, timeout_s=30)
def fire(n, fn):
    barrier = threading.Barrier(n)
    out = [None] * n
    def worker(i):
        barrier.wait()
        try:
            out[i] = fn(i)
        except Exception as exc:
            out[i] = {"status": None, "code": "exc:%r" % exc}
    ts = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
    for t in ts: t.start()
    for t in ts: t.join()
    return out
'''


def test_exec_rate_and_concurrency_limits(it_env):
    r = it_env.agent(_PARALLEL + """
results = fire(10, lambda i: res(cb.exec(["sleep", "3"], %r)))
jobs = [x["body"]["job_id"] for x in results if x["status"] == 202]
finals = [poll(j, deadline=30, cl=cb) for j in jobs]
emit({"results": [{"status": x["status"], "code": x["code"],
                   "retry_after_s": (x.get("fields") or {}).get("retry_after_s")} for x in results],
      "finals": [(f or {}).get("state") for f in finals]})
""" % TARGET)
    statuses = [x["status"] for x in r["results"]]
    codes = [x["code"] for x in r["results"] if x["status"] != 202]
    log("agent(B): 10 concurrent POST /v1/exec -> statuses=%s non-202 codes=%s; accepted jobs ended %s" % (
        sorted(statuses, key=str), sorted(set(map(str, codes))), r["finals"]))
    accepted = statuses.count(202)
    assert 1 <= accepted <= 2, statuses
    assert statuses.count(429) == 10 - accepted, statuses
    assert set(codes) == {"rate_limited"}, codes
    assert all(s == "exited" for s in r["finals"]), r["finals"]


def test_too_many_streams(it_env):
    r = it_env.agent(_PARALLEL + """
def follow(i):
    x = cb.logs(%r, tail=1, follow=True, timeout_s=20)
    o = res(x)
    o["n_events"] = len(x.body) if isinstance(x.body, list) else 0
    o["body"] = None
    return o
results = fire(4, follow)
emit({"results": [{"status": x["status"], "code": x["code"], "n_events": x.get("n_events")}
                  for x in results]})
""" % TARGET)
    res = r["results"]
    log("agent(B): 4 concurrent GET /v1/logs?follow=1 (max_streams=2) -> %s" % res)
    served = [x for x in res if x["status"] == 200]
    refused = [x for x in res if x["status"] == 429]
    assert 1 <= len(served) <= 2 and served[0]["n_events"] > 0, res
    assert len(refused) == 4 - len(served) and {x["code"] for x in refused} == {"too_many_streams"}, res
