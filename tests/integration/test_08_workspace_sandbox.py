"""8. Workspace sandbox (task 09, [sandbox] workspace_root -> /work-view).

A tiny python project lives in the shared host workspace dir; the agent
creates a sandbox (python:3.13-slim, sleep 300) with workspace
/work-view/proj, runs its tests inside (stdlib unittest; no pip), then
deletes the sandbox. Escapes ('..' and a symlink out of the root) -> 403.
"""

import os

import pytest

from itlib import ENABLED, PY_IMG, SKIP_REASON, inspect, log, wait_for

pytestmark = [pytest.mark.integration, pytest.mark.skipif(not ENABLED, reason=SKIP_REASON)]

SBX = "dockerctl-sbx-it08"

_TEST_SRC = '''import unittest

from calc import add


class CalcTest(unittest.TestCase):
    def test_add(self):
        self.assertEqual(add(2, 3), 5)

    def test_add_negative(self):
        assert add(-1, 1) == 0


if __name__ == "__main__":
    unittest.main()
'''


@pytest.fixture
def project(it_env):
    proj = os.path.join(it_env.ws, "proj")
    os.makedirs(proj, exist_ok=True)
    with open(os.path.join(proj, "calc.py"), "w") as fh:
        fh.write("def add(a, b):\n    return a + b\n")
    with open(os.path.join(proj, "test_calc.py"), "w") as fh:
        fh.write(_TEST_SRC)
    os.chmod(proj, 0o777)
    link = os.path.join(it_env.ws, "escape")
    if not os.path.lexists(link):
        os.symlink("/etc", link)
    it_env.track_container(SBX)
    it_env.track_container("dockerctl-sbx-it08x")
    return proj


def test_workspace_sandbox_runs_project_tests(it_env, project):
    r = it_env.agent("""
s = c.sandbox_create(%r, argv=["sleep", "300"], workspace="/work-view/proj", name_suffix="it08")
e = j = st = None
if s.status == 201:
    e = c.exec(["python3", "-B", "-m", "unittest", "discover", "-v", "-s", "/workspace"], %r)
    if e.status == 202:
        j = poll(e.body["job_id"], deadline=60)
        st = stream_text(e.body["job_id"])
emit({"create": res(s), "exec": res(e) if e else None, "job": j, "stream": st})
""" % (PY_IMG, SBX))
    log("agent: POST /v1/containers workspace=/work-view/proj -> %s %s" % (
        r["create"]["status"], r["create"]["body"]))
    assert r["create"]["status"] == 201 and r["create"]["body"]["container"] == SBX, r["create"]
    mounts = inspect(SBX, "{{range .Mounts}}{{.Source}}->{{.Destination}} rw={{.RW}};{{end}}")
    log("host: %s mounts: %s workdir=%s" % (SBX, mounts, inspect(SBX, "{{.Config.WorkingDir}}")))
    assert "%s->/workspace" % project in mounts
    out = (r["stream"] or {}).get("stdout", "") + (r["stream"] or {}).get("stderr", "")
    log("agent: exec python3 -m unittest in %s -> state=%s exit=%s output:\n%s" % (
        SBX, (r["job"] or {}).get("state"), (r["job"] or {}).get("exit_code"), out.strip()))
    assert r["exec"]["status"] == 202, r["exec"]
    assert r["job"]["state"] == "exited" and r["job"]["exit_code"] == 0, r["job"]
    assert "Ran 2 tests" in out and "OK" in out

    d = it_env.agent("emit(res(c.container_delete(%r)))" % SBX)
    log("agent: DELETE /v1/containers/%s -> %s %s" % (SBX, d["status"], d["body"]))
    assert d["status"] == 200 and d["body"].get("removed") is True
    wait_for(lambda: inspect(SBX, "{{.Id}}") is None, 30, what="sandbox removed")
    log("host: %s is gone" % SBX)


def test_workspace_escape_denied(it_env, project):
    r = it_env.agent("""
out = {}
for ws in ["/work-view/../etc", "/etc", "../", "/work-view/escape"]:
    out[ws] = res(c.sandbox_create(%r, argv=["sleep", "5"], workspace=ws, name_suffix="it08x"))
emit(out)
""" % PY_IMG)
    for ws, x in r.items():
        log("agent: POST /v1/containers workspace=%s -> %s %s %s" % (ws, x["status"], x["code"], x["fields"]))
    assert all(x["status"] == 403 and x["code"] == "scope_denied" for x in r.values()), r
    assert inspect("dockerctl-sbx-it08x", "{{.Id}}") is None
