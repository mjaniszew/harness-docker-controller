"""RV-05/RV-06 (task 05): a REAL install.sh run against a fake root.

PREFIX points every install path into tmp; recording shims stand in for
docker/getent/useradd/usermod/systemctl/chown; the real openssl issues the
CA + server cert. Nothing touches the host or the Docker daemon.
"""

import os
import shutil
import stat
import subprocess

import pytest

from _install_harness import DOCKER, GATEWAYS, RECORDER
from _rv_helpers import REPO_ROOT, write_exe


def _setup(tmp_path):
    if shutil.which("openssl") is None:
        pytest.skip("openssl CLI not available")
    work = tmp_path / "repo"
    for d in ("packaging", "config", "dockerctl"):
        shutil.copytree(REPO_ROOT / d, work / d)
    shutil.copy(REPO_ROOT / "confirm_helper.py", work / "confirm_helper.py")
    shutil.copy(REPO_ROOT / "install.sh", work / "install.sh")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    log = tmp_path / "calls.log"
    log.write_text("")
    write_exe(bindir / "docker", DOCKER.format(log=log))
    for name in ("getent", "useradd", "usermod", "systemctl", "chown"):
        write_exe(bindir / name, RECORDER.format(log=log) + "exit 0\n")
    env = dict(os.environ)
    env.update(PATH=str(bindir) + os.pathsep + env.get("PATH", ""), PREFIX=str(tmp_path / "root"),
               DOCKERCTL_ACCEPT_FROM="net-a net-b", DOCKERCTL_AGENT_SERVICE="harness",
               DOCKERCTL_COMPOSE_DIR="/srv/agent", TMPDIR=str(tmp_path))
    return work, env, log


def _install(work, env, *args):
    return subprocess.run(["bash", str(work / "install.sh"), *args], cwd=str(work), env=env,
                          capture_output=True, text=True, timeout=120)


def _mode(path):
    return stat.S_IMODE(os.stat(path).st_mode)


def test_fake_root_install_deploys_everything(tmp_path):
    work, env, log = _setup(tmp_path)
    proc = _install(work, env)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    root = tmp_path / "root"
    expect = {
        "opt/dockerctl/dockerctl/__init__.py": None,
        "opt/dockerctl/confirm_helper.py": None,
        "etc/systemd/system/dockerctl.service": 0o644,
        "etc/systemd/system/dockerctl-watchdog.service": 0o644,
        "etc/systemd/system/dockerctl-watchdog.timer": 0o644,
        "usr/local/bin/dockerctl-watchdog": 0o755,
        "usr/local/bin/dockerctl-confirm": 0o755,
        "etc/logrotate.d/dockerctl": 0o644,
        "etc/dockerctl/watchdog.env": 0o644,
        "etc/dockerctl/dockerctl.ini": 0o640,
        "var/lib/dockerctl/tokens/token": 0o640,
        "var/lib/dockerctl/tokens/ca.crt": 0o644,
        "var/lib/dockerctl/server.key": 0o640,
        "var/lib/dockerctl/ca/ca.key": 0o600,
    }
    for rel, mode in expect.items():
        path = root / rel
        assert path.is_file(), rel
        if mode is not None:
            assert _mode(path) == mode, (rel, oct(_mode(path)))
    ini = (root / "etc/dockerctl/dockerctl.ini").read_text()
    assert "accept_from = net-a,net-b" in ini and "operable = net-a,net-b" in ini, ini
    assert "agent_service = harness" in ini and "pinned_project_dir = /srv/agent" in ini, ini
    assert "state_dir = %s" % (root / "var/lib/dockerctl") in ini, ini
    wd = (root / "etc/dockerctl/watchdog.env").read_text()
    assert "DOCKERCTL_AGENT_SERVICE=harness" in wd and "DOCKERCTL_COMPOSE_DIR=/srv/agent" in wd, wd
    text = subprocess.run(["openssl", "x509", "-noout", "-text", "-in",
                           str(root / "var/lib/dockerctl/server.crt")],
                          capture_output=True, text=True).stdout
    for gw in GATEWAYS.values():
        assert "IP Address:%s" % gw in text, text
    assert "-----BEGIN" in (root / "var/lib/dockerctl/server.key").read_text()
    assert "ENCRYPTED" not in (root / "var/lib/dockerctl/server.key").read_text()
    confirm = (root / "usr/local/bin/dockerctl-confirm").read_text()
    assert "confirm_helper.py" in confirm
    calls = log.read_text()
    assert "systemctl enable --now dockerctl.service" in calls
    assert "systemctl enable --now dockerctl-watchdog.timer" in calls


def test_rerun_is_idempotent(tmp_path):
    work, env, _log = _setup(tmp_path)
    assert _install(work, env).returncode == 0
    root = tmp_path / "root"
    keep = {rel: (root / rel).read_bytes() for rel in
            ("var/lib/dockerctl/ca/ca.crt", "var/lib/dockerctl/tokens/token", "etc/dockerctl/dockerctl.ini")}
    (root / "etc/dockerctl/dockerctl.ini").write_text((root / "etc/dockerctl/dockerctl.ini").read_text()
                                                       + "\n; operator edit\n")
    proc = _install(work, env)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert (root / "var/lib/dockerctl/ca/ca.crt").read_bytes() == keep["var/lib/dockerctl/ca/ca.crt"]
    assert (root / "var/lib/dockerctl/tokens/token").read_bytes() == keep["var/lib/dockerctl/tokens/token"]
    assert "; operator edit" in (root / "etc/dockerctl/dockerctl.ini").read_text()


def test_dry_run_writes_nothing_under_fake_root(tmp_path):
    work, env, _log = _setup(tmp_path)
    proc = _install(work, env, "--dry-run")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    root = tmp_path / "root"
    written = [str(p) for p in root.rglob("*") if p.is_file()] if root.exists() else []
    assert written == [], written
    assert "«masked»" in proc.stdout or "masked" in proc.stdout


def test_ownership_keeps_ca_root_only_and_presets_daemon_writable_paths(tmp_path):
    """With a root-owned 0750 state root (no StateDirectory), the installer
    must keep ca/ root-only and pre-create what the daemon writes at the
    top level (last-good.jsonl, the docker CLI config dir)."""
    work, env, log = _setup(tmp_path)
    proc = _install(work, env)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    root = tmp_path / "root" / "var/lib/dockerctl"
    assert (root / "last-good.jsonl").is_file() and _mode(root / "last-good.jsonl") == 0o640
    assert (root / ".docker").is_dir() and _mode(root / ".docker") == 0o700
    calls = [ln for ln in log.read_text().splitlines() if ln.startswith("chown ")]
    joined = "\n".join(calls)
    assert "root:root %s" % (root / "ca") in joined, joined
    assert str(root / "ca/ca.key") in joined
    for path in ("last-good.jsonl", ".docker", "audit", "confirm", "compose"):
        assert any(c.startswith("chown") and "dockerctl:dockerctl" in c and str(root / path) in c
                   for c in calls), (path, joined)
    assert not any("dockerctl:" in c and str(root / "ca") in c for c in calls), joined
