"""RV-10: the agent-side client covers 2 of 11 routes; request() has no body.

Correct behaviour: ``request()`` sends a JSON body, there is one helper per
route (``exec`` shown here), and ``<secrets_dir>/ca.crt`` is the default
trust anchor.
"""

import json

import pytest



class _Resp:
    status = 202

    def __init__(self, body):
        self._body = json.dumps(body).encode()

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


@pytest.fixture
def capture(monkeypatch):
    import client.dockerctl_client as mod

    seen = []

    def fake_urlopen(req, timeout=None, context=None):
        seen.append({"url": req.full_url, "method": req.get_method(), "data": req.data,
                     "headers": dict(req.header_items()), "context": context})
        return _Resp({"job_id": "j1"})

    monkeypatch.setattr(mod.urllib.request, "urlopen", fake_urlopen)
    return mod, seen


def test_request_sends_json_body(capture):
    mod, seen = capture
    c = mod.DockerCtlClient("http://gw:8443", token="t" * 64)  # task 04: https needs a CA
    res = c.request("POST", "/v1/exec", json_body={"container": "bob-the-agent", "argv": ["true"]})
    assert res.ok
    assert json.loads(seen[0]["data"]) == {"container": "bob-the-agent", "argv": ["true"]}


def test_exec_helper_posts_v1_exec(capture):
    mod, seen = capture
    c = mod.DockerCtlClient("http://gw:8443", token="t" * 64)  # task 04: https needs a CA
    res = c.exec(["echo", "hi"], container="bob-the-agent")
    assert res.ok
    assert seen[0]["method"] == "POST" and seen[0]["url"].endswith("/v1/exec")
    sent = json.loads(seen[0]["data"])
    assert sent["argv"] == ["echo", "hi"] and sent["container"] == "bob-the-agent"


def test_secrets_dir_ca_crt_is_default_trust(capture, tmp_path, monkeypatch):
    mod, seen = capture
    (tmp_path / "token").write_text("t" * 64)
    (tmp_path / "ca.crt").write_text("dummy")
    cafiles = []

    def fake_ctx(*a, **k):
        cafiles.append(k.get("cafile"))
        return object()

    monkeypatch.setattr(mod.ssl, "create_default_context", fake_ctx)
    c = mod.DockerCtlClient("https://gw:8443", secrets_dir=str(tmp_path))
    c.health()
    assert str(tmp_path / "ca.crt") in [str(x) for x in cafiles], cafiles


def test_ca_resolution_order_and_fail_closed(capture, tmp_path, monkeypatch):
    mod, seen = capture
    cafiles = []
    monkeypatch.setattr(mod.ssl, "create_default_context",
                        lambda *a, **k: cafiles.append(k.get("cafile")) or object())
    explicit = tmp_path / "explicit.crt"
    explicit.write_text("x")
    (tmp_path / "ca.crt").write_text("x")
    mod.DockerCtlClient("https://gw:8443", token="t" * 64, secrets_dir=str(tmp_path),
                        ca_file=str(explicit)).health()
    assert cafiles[-1] == str(explicit)
    monkeypatch.setattr(mod, "DEFAULT_SECRETS_CA_PATH", str(tmp_path / "missing.crt"))
    res = mod.DockerCtlClient("https://gw:8443", token="t" * 64,
                              secrets_dir=str(tmp_path / "nowhere")).health()
    assert not res.ok and res.error["code"] == "no_ca", res
    assert len(seen) == 1, "no request may be sent without a CA over https"


ROUTE_CASES = [
    ("version", (), {}, "GET", "/v1/version", None),
    ("exec_status", ("j1",), {}, "GET", "/v1/exec/j1", None),
    ("exec_cancel", ("j1",), {}, "DELETE", "/v1/exec/j1", None),
    ("run", ("img:1", ["echo", "x"]), {"network": "n1"}, "POST", "/v1/run",
     {"image": "img:1", "argv": ["echo", "x"], "network": "n1"}),
    ("logs", ("c1",), {"tail": 5, "since": 30}, "GET", "/v1/logs?container=c1&tail=5&since=30", None),
    ("compose", ("restart",), {"service": "s1"}, "POST", "/v1/compose", {"action": "restart", "service": "s1"}),
    ("confirm_redeem", ("int-1",), {}, "POST", "/v1/confirm", {"intent_id": "int-1"}),
    ("containers", (), {}, "GET", "/v1/containers", None),
    ("container", ("c1",), {}, "GET", "/v1/containers/c1", None),
    ("sandbox_create", ("img:1",), {"name_suffix": "t1"}, "POST", "/v1/containers",
     {"image": "img:1", "name_suffix": "t1"}),
    ("container_start", ("c1",), {}, "POST", "/v1/containers/c1/start", {}),
    ("container_stop", ("c1",), {}, "POST", "/v1/containers/c1/stop", {}),
    ("container_restart", ("c1",), {}, "POST", "/v1/containers/c1/restart", {}),
    ("container_delete", ("c1",), {"confirmation_token": "tok"}, "DELETE", "/v1/containers/c1",
     {"confirmation_token": "tok"}),
    ("container_recreate", ("c1",), {"image": "img:2"}, "POST", "/v1/containers/c1/recreate", {"image": "img:2"}),
    ("self_restart", (), {}, "POST", "/v1/self/restart", {}),
    ("self_update", ("img:2",), {}, "POST", "/v1/self/update", {"image": "img:2"}),
]


@pytest.mark.parametrize("name,args,kwargs,method,path,body", ROUTE_CASES, ids=[c[0] for c in ROUTE_CASES])
def test_route_helpers(capture, name, args, kwargs, method, path, body):
    mod, seen = capture
    c = mod.DockerCtlClient("http://gw:8443", token="t" * 64)
    getattr(c, name)(*args, **kwargs)
    assert seen[0]["method"] == method and seen[0]["url"] == "http://gw:8443" + path, seen[0]
    sent = json.loads(seen[0]["data"]) if seen[0]["data"] else None
    assert sent == body, sent
    if method in ("POST", "DELETE"):
        hdrs = {k.lower(): v for k, v in seen[0]["headers"].items()}
        assert hdrs.get("idempotency-key"), hdrs
