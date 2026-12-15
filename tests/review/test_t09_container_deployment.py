"""Task 09 (RV-27 + harness integration): bind-failure exit code, sandbox
workspace mounts, env-free client config, adapter approval_mode."""

import json
import os
from types import SimpleNamespace

import pytest

from _rv_helpers import call, ctx, err_code, make_api, make_cfg

# ---- RV-27: a gateway bind failure is a structured boot error ----


def test_bind_failure_exits_6_with_structured_event(monkeypatch, capsys):
    from dockerctl import dockerctl as d

    class FakeDaemon:
        def __init__(self, cfg, **kw):
            pass

        def start(self):
            raise OSError(99, "Cannot assign requested address")

    monkeypatch.setattr(d, "load_config", lambda path: SimpleNamespace())
    monkeypatch.setattr(d, "Daemon", FakeDaemon)
    assert d.main(["--config", "/nonexistent.ini"]) == 6
    err = capsys.readouterr().err
    assert '"event":"boot_bind_failed"' in err and "Cannot assign requested address" in err


# ---- sandbox / run workspace mounts ----


def _api_with_workspace(tmp_path, executor):
    host = tmp_path / "host-projects"
    (host / "proj").mkdir(parents=True)
    (host / "proj" / "test_x.py").write_text("def test_x():\n    assert True\n")
    cfg = make_cfg(tmp_path)
    cfg.sandbox = SimpleNamespace(workspace_root=str(host), workspace_container_root="/app/projects")
    return make_api(tmp_path, executor=executor, cfg=cfg), host


def _executor():
    from dockerctl.executor import DockerExecutor

    calls = []

    def runner(argv, timeout_s=None):
        calls.append(list(argv))
        if argv[0] == "create":
            return (0, "cid-ws\n", "")
        if argv[0] == "wait":
            return (0, "0\n", "")
        if argv[0] == "inspect" and "-f" in argv:
            return (0, "2026-12-15T10:00:00Z\n", "")
        return (0, "", "")

    ex = DockerExecutor(runner=runner, argv_allowlist=["bob-the-agent"])
    ex._t09_calls = calls
    return ex


def _create_argv(ex):
    return [c for c in ex._t09_calls if c[0] == "create"][0]


@pytest.mark.parametrize("workspace", ["/app/projects/proj", "proj"])
def test_sandbox_workspace_mounted_at_workspace(tmp_path, workspace):
    ex = _executor()
    api, host = _api_with_workspace(tmp_path, ex)
    status, body, _ = call(api, ctx("/v1/containers", body={
        "image": "bob-the-agent:v1", "argv": ["sleep", "60"], "workspace": workspace}))
    assert status == 201, body
    argv = _create_argv(ex)
    mount = argv[argv.index("--mount") + 1]
    assert mount == "type=bind,source=%s,target=/workspace" % (host / "proj"), mount
    assert argv[argv.index("--workdir") + 1] == "/workspace"


def test_run_workspace_readonly(tmp_path):
    ex = _executor()
    api, host = _api_with_workspace(tmp_path, ex)
    status, body, _ = call(api, ctx("/v1/run", body={
        "image": "bob-the-agent:v1", "argv": ["ls"], "ttl_s": 5, "workspace": "proj",
        "workspace_readonly": True}))
    assert status == 202, body
    argv = _create_argv(ex)
    assert argv[argv.index("--mount") + 1].endswith(",target=/workspace,readonly")


@pytest.mark.parametrize("bad,status,code", [
    ("/app/projects/../etc", 403, "scope_denied"),
    ("/etc", 403, "scope_denied"),
    ("../outside", 403, "scope_denied"),
    ("link-out", 403, "scope_denied"),
    ("missing-dir", 400, "invalid_argument"),
    ("pro,j", 400, "invalid_argument"),
])
def test_workspace_escapes_refused(tmp_path, bad, status, code):
    ex = _executor()
    api, host = _api_with_workspace(tmp_path, ex)
    os.symlink("/etc", host / "link-out")
    s, body, _ = call(api, ctx("/v1/containers", body={
        "image": "bob-the-agent:v1", "workspace": bad}))
    assert (s, err_code(body)) == (status, code), (bad, body)
    if code == "scope_denied":
        assert body["error"]["fields"].get("key") == "workspace"
    assert not [c for c in ex._t09_calls if c[0] == "create"]


def test_workspace_without_sandbox_config_is_refused(tmp_path):
    ex = _executor()
    api = make_api(tmp_path, executor=ex)
    s, body, _ = call(api, ctx("/v1/containers", body={"image": "bob-the-agent:v1", "workspace": "x"}))
    assert (s, err_code(body)) == (403, "scope_denied"), body


def test_sandbox_config_section(tmp_path):
    from dockerctl.config import ConfigError, load_config

    root = tmp_path / "ws"
    root.mkdir()
    base = ("[server]\nlisten_port = 8443\n\n[networks]\naccept_from = t\noperable = t\n\n"
            "[auth]\n\n[limits]\n\n[sandbox]\n")
    p = tmp_path / "a.ini"
    p.write_text(base + "workspace_root = %s\nworkspace_container_root = /app/projects\n" % root)
    cfg = load_config(str(p))
    assert cfg.sandbox.workspace_root == str(root)
    assert cfg.sandbox.workspace_container_root == "/app/projects"
    p.write_text(base + "workspace_root = /\nworkspace_container_root = /app/projects\n")
    with pytest.raises(ConfigError):
        load_config(str(p))
    p.write_text(base + "workspace_root = relative/path\n")
    with pytest.raises(ConfigError):
        load_config(str(p))


# ---- env-free client config: <secrets_dir>/base_url ----


def test_client_base_url_from_secrets_dir(tmp_path, monkeypatch):
    import client.dockerctl_client as mod

    (tmp_path / "base_url").write_text("https://172.20.0.1:8443\n")
    c = mod.DockerCtlClient(None, secrets_dir=str(tmp_path))
    assert c.base_url == "https://172.20.0.1:8443"
    monkeypatch.setattr(mod, "DEFAULT_SECRETS_BASE_URL_PATH", str(tmp_path / "base_url"))
    assert mod.DockerCtlClient(None).base_url == "https://172.20.0.1:8443"


def test_cli_works_without_base_url_env(tmp_path, monkeypatch):
    import importlib.util

    from _rv_helpers import REPO_ROOT

    (tmp_path / "base_url").write_text("http://gw:8443\n")
    spec = importlib.util.spec_from_loader("cli", loader=None)
    cli = importlib.util.module_from_spec(spec)
    exec(compile((REPO_ROOT / "client" / "dockerctl").read_text(), "dockerctl", "exec"), cli.__dict__)
    seen = []

    class Res:
        ok, status, body, error, guidance, degraded = True, 200, {"status": "ok"}, None, "", False

    monkeypatch.delenv("DOCKERCTL_BASE_URL", raising=False)
    monkeypatch.setattr(cli.DockerCtlClient, "health", lambda self: seen.append(self.base_url) or Res())
    assert cli.main(["--secrets-dir", str(tmp_path), "health"]) == 0
    assert seen == ["http://gw:8443"]


def test_cli_options_before_double_dash_are_not_swallowed():
    """The SKILL.md recipe: options between the image and `--` must be parsed
    as options, and everything after `--` (even -m/-q) is the argv."""
    import importlib.util

    from _rv_helpers import REPO_ROOT

    spec = importlib.util.spec_from_loader("cli2", loader=None)
    cli = importlib.util.module_from_spec(spec)
    exec(compile((REPO_ROOT / "client" / "dockerctl").read_text(), "dockerctl", "exec"), cli.__dict__)
    a = cli._build_parser().parse_args(
        ["run", "python:3.13-slim", "--workspace", "/app/projects/x", "--ttl-s", "600",
         "--", "python3", "-m", "pytest", "-q"])
    assert a.workspace == "/app/projects/x" and a.ttl_s == 600
    assert a.argv == ["python3", "-m", "pytest", "-q"]
    b = cli._build_parser().parse_args(["exec", "sbx", "--", "ls", "-la"])
    assert b.argv == ["ls", "-la"]


def _load_cli(name):
    import importlib.util

    from _rv_helpers import REPO_ROOT

    spec = importlib.util.spec_from_loader(name, loader=None)
    cli = importlib.util.module_from_spec(spec)
    exec(compile((REPO_ROOT / "client" / "dockerctl").read_text(), "dockerctl", "exec"), cli.__dict__)
    return cli


@pytest.mark.parametrize("argv, key", [
    # the natural agent placement (found in the live bob run): after the subcommand
    (["sandbox-create", "python:3.13-slim", "--idempotency-key", "k1", "--name-suffix", "x"], "k1"),
    (["exec", "sbx", "--idempotency-key", "k2", "--", "ls"], "k2"),
    # the original global placement keeps working
    (["--idempotency-key", "k3", "container-delete", "sbx"], "k3"),
    (["container-delete", "sbx"], None),
])
def test_cli_idempotency_key_accepted_after_the_subcommand(argv, key):
    a = _load_cli("cli3")._build_parser().parse_args(argv)
    assert a.idempotency_key == key


def test_cli_global_option_after_subcommand_does_not_clobber_global():
    cli = _load_cli("cli4")
    a = cli._build_parser().parse_args(["--idempotency-key", "g", "exec", "sbx", "--", "ls"])
    assert a.idempotency_key == "g" and a.argv == ["ls"]
    b = cli._build_parser().parse_args(["--timeout-s", "3", "health"])
    assert b.timeout_s == 3.0
    c = cli._build_parser().parse_args(["health", "--timeout-s", "4"])
    assert c.timeout_s == 4.0
