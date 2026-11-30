# P1 plan row 14/18 boot fail-closed conformance (P1 review blocker rows 1).
#
# Both tests below spawn the real daemon entry point in a subprocess and
# assert refuse-to-start exit codes. NO network/ports/TLS are touched: the
# daemon exits BEFORE Daemon.start(), so no listener is ever created, no
# TLS material is loaded, and nothing binds a socket.

import os
import pathlib
import subprocess
import sys


REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]


def _write_ini(path, state_dir, auth_lines):
    lines = []
    lines.append("[server]")
    lines.append("listen_port = 8443")
    lines.append("allow_loopback = false")
    lines.append("state_dir = %s" % state_dir)
    lines.append("")
    lines.append("[networks]")
    lines.append("accept_from = testnet")
    lines.append("operable = testnet")
    lines.append("cache_refresh_s = 15")
    lines.append("")
    lines.append("[auth]")
    lines.extend(auth_lines)
    lines.append("")
    lines.append("[limits]")
    lines.append("exec_start_per_min = 30")
    lines.append("concurrent_execs = 4")
    lines.append("compose_ops_per_min = 2")
    lines.append("control_ops_per_min = 60")
    lines.append("ring_buffer_bytes = 5242880")
    lines.append("total_buffered_bytes = 33554432")
    lines.append("logs_tail_default = 200")
    lines.append("logs_tail_max = 1000")
    lines.append("follow_timeout_s = 60")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _run_boot(config_path, env):
    # No network/ports/TLS: the daemon is expected to exit before start().
    return subprocess.run(
        [sys.executable, "-m", "dockerctl.dockerctl", "--config", str(config_path)],
        env=env,
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_boot_exits_4_when_gateway_unresolvable(tmp_path):
    # Row 18 conformance pin (allowed GREEN-at-RED per spec, do not fabricate
    # a failure): accept_from network unresolvable at boot -> non-zero exit,
    # refuse-to-start, never 0.0.0.0. The stub docker CLI always exits 1, so
    # every `docker network inspect` fails and boot refuses at gateway
    # resolution, before any TLS/listener work. Exits within ~2 s.
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    ini_path = _write_ini(
        tmp_path / "dockerctl.ini",
        str(state_dir),
        ["boot_fail_closed = true", "keys = somekey"],
    )

    stub_dir = tmp_path / "stubbin"
    stub_dir.mkdir()
    stub_docker = stub_dir / "docker"
    stub_docker.write_text("#!/bin/sh\nexit 1\n")
    stub_docker.chmod(0o700)

    env = {**os.environ, "PATH": str(stub_dir) + os.pathsep + os.environ.get("PATH", "")}
    proc = _run_boot(ini_path, env)

    assert proc.returncode == 4
    assert "boot_gateway_unresolved" in proc.stderr
    assert "daemon_started" not in proc.stdout
    assert not (state_dir / "server.crt").exists()  # TLS material never touched


def test_boot_exits_3_when_zero_credentials(tmp_path):
    # Row 14 conformance pin: zero credentials from ALL sources (no `keys`
    # line, nonexistent keys_file, empty tokens dir) with
    # boot_fail_closed = true -> exit 3. CredentialStore is constructed
    # BEFORE any network inspect, so the docker binary is irrelevant here;
    # no PATH stub needed. If the run ever reached network inspect (it must
    # not), the missing docker binary would produce exit 4/5 and this test
    # would fail loudly — acceptable canary. DOCKERCTL_* (contract-mode)
    # env vars MUST NOT leak in from the outer pytest process.
    state_dir = tmp_path / "state"
    tokens_dir = state_dir / "tokens"
    tokens_dir.mkdir(parents=True)  # real, existing, EMPTY tokens dir
    keys_file = state_dir / "does-not-exist.keys"

    ini_path = _write_ini(
        tmp_path / "dockerctl.ini",
        str(state_dir),
        [
            "boot_fail_closed = true",
            "keys_file = %s" % keys_file,
        ],
    )

    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("DOCKERCTL_")
    }
    proc = _run_boot(ini_path, env)

    assert proc.returncode == 3
    assert "boot_fail_closed_zero_credentials" in proc.stderr
    assert "daemon_started" not in proc.stdout
