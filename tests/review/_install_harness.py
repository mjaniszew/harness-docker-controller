"""Hermetic install.sh harness: ``--dry-run`` only, with PATH shims.

The real script is copied into tmp; the ACCEPT_FROM array is rewritten to two
networks so multi-gateway behaviour can be observed. A recording ``docker``
shim answers ``network inspect`` with a distinct gateway per network;
``openssl``/``getent``/``useradd``/``usermod``/``systemctl``/``install``/
``chown`` shims only record. TMPDIR is pointed at tmp so ``mktemp`` files are
observable. Nothing touches the real host or Docker daemon.
"""

import os
import re
import shutil
import subprocess

from _rv_helpers import REPO_ROOT, write_exe

GATEWAYS = {"net-a": "172.30.0.1", "net-b": "172.31.0.1"}

RECORDER = """#!/bin/sh
printf '%s' "$(basename "$0")" >> "{log}"
for a in "$@"; do printf ' %s' "$a" >> "{log}"; done
printf '\\n' >> "{log}"
"""

DOCKER = RECORDER + """
case "$1 $2" in
  "network inspect")
    for last in "$@"; do :; done
    case "$last" in
      net-a) echo '[{{"Subnet":"172.30.0.0/16","Gateway":"172.30.0.1"}}]' ;;
      net-b) echo '[{{"Subnet":"172.31.0.0/16","Gateway":"172.31.0.1"}}]' ;;
      *) echo '[{{"Subnet":"172.29.0.0/16","Gateway":"172.29.0.1"}}]' ;;
    esac ;;
esac
exit 0
"""


def run_install_dry(tmp_path):
    work = tmp_path / "repo"
    shutil.copytree(REPO_ROOT / "packaging", work / "packaging")
    shutil.copytree(REPO_ROOT / "config", work / "config")
    shutil.copytree(REPO_ROOT / "dockerctl", work / "dockerctl")
    shutil.copy(REPO_ROOT / "confirm_helper.py", work / "confirm_helper.py")
    src = (REPO_ROOT / "install.sh").read_text()
    src = re.sub(r'^ACCEPT_FROM=\(.*\)$', 'ACCEPT_FROM=("net-a" "net-b")', src, flags=re.M)
    script = work / "install.sh"
    script.write_text(src)
    bindir = tmp_path / "bin"
    bindir.mkdir()
    log = tmp_path / "calls.log"
    log.write_text("")
    write_exe(bindir / "docker", DOCKER.format(log=log))
    for name in ("openssl", "getent", "useradd", "usermod", "systemctl", "install",
                 "chown", "chmod"):
        write_exe(bindir / name, RECORDER.format(log=log) + "exit 0\n")
    tmpdir = tmp_path / "tmpdir"
    tmpdir.mkdir()
    env = dict(os.environ)
    env["PATH"] = str(bindir) + os.pathsep + env.get("PATH", "")
    env["TMPDIR"] = str(tmpdir)
    proc = subprocess.run(["bash", str(script), "--dry-run"], cwd=str(work), env=env,
                          capture_output=True, text=True, timeout=60)
    tmp_files = {p.name: p.read_text(errors="replace") for p in tmpdir.iterdir() if p.is_file()}
    return proc, log.read_text(), tmp_files
