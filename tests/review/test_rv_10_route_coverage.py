"""RV-10 (task 04): every daemon route has a client method, a CLI
subcommand and a Hermes function; every listed route is really dispatched.

dockerctl/routes.py ROUTES is the authoritative route table.
"""

import importlib.util
import re

import pytest

from _rv_helpers import REPO_ROOT, call, ctx, make_api


def _routes():
    try:
        from dockerctl.routes import ROUTES
    except ImportError:  # RED: the route table does not exist yet
        return [{"verb": "GET", "path": "/missing-route-table", "client": "missing_route_table"}]
    return ROUTES


def _cli_parser():
    spec = importlib.util.spec_from_loader("dockerctl_cli", loader=None)
    mod = importlib.util.module_from_spec(spec)
    src = (REPO_ROOT / "client" / "dockerctl").read_text()
    exec(compile(src, str(REPO_ROOT / "client" / "dockerctl"), "exec"), mod.__dict__)
    return mod._build_parser()


def _subcommands(parser):
    for action in parser._actions:
        if getattr(action, "choices", None) and isinstance(action.choices, dict):
            return set(action.choices)
    return set()


def test_route_table_is_complete_and_unique():
    routes = _routes()
    keys = [(r["verb"], r["path"]) for r in routes]
    assert len(keys) == len(set(keys))
    assert ("GET", "/health") in keys and ("POST", "/v1/self/update") in keys
    assert len(routes) >= 21


@pytest.mark.parametrize("route", _routes(), ids=lambda r: "%s %s" % (r["verb"], r["path"]))
def test_every_route_is_dispatched(tmp_path, route):
    if route["path"] in ("/health", "/v1/version"):
        src = (REPO_ROOT / "dockerctl" / "middleware.py").read_text()
        assert '"%s"' % route["path"] in src
        return
    api = make_api(tmp_path)
    path = re.sub(r"\{[a-z_]+\}", "x1", route["path"])
    status, body, _ = call(api, ctx(path, method=route["verb"], body={} if route["verb"] != "GET" else None))
    msg = ((body or {}).get("error") or {}).get("message", "") if isinstance(body, dict) else ""
    assert not (status == 404 and msg == "no such endpoint"), (route, status, body)


@pytest.mark.parametrize("route", _routes(), ids=lambda r: r["client"])
def test_every_route_has_client_cli_and_hermes(route):
    from client.dockerctl_client import DockerCtlClient
    import hermes.dockerctl_tool as hermes

    assert callable(getattr(DockerCtlClient, route["client"], None)), route
    assert route["client"].replace("_", "-") in _subcommands(_cli_parser()), route
    assert callable(getattr(hermes, route["client"], None)), route
