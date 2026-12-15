"""RV-05: install.sh certificate provisioning is broken.

Correct behaviour: every gateway lands in subjectAltName; the ext file is
not polluted by the ``run`` log line and dry-run writes no ext file; the
server key is generated unencrypted (-noenc / -nodes).
"""

import pytest

from _install_harness import GATEWAYS, run_install_dry

XF = pytest.mark.xfail(
    strict=True,
    reason="RV-05: install.sh cert provisioning broken -> docs/tasks/05-packaging-install-watchdog.md",
)


@XF
def test_san_lists_every_gateway(tmp_path):
    proc, _calls, tmp_files = run_install_dry(tmp_path)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    expected = "subjectAltName=IP:%s,IP:%s" % (GATEWAYS["net-a"], GATEWAYS["net-b"])
    seen = proc.stdout + "".join(tmp_files.values())
    assert expected in seen, "SAN list lost a gateway; output:\n%s\nfiles:%r" % (proc.stdout, tmp_files)


@XF
def test_dry_run_writes_no_polluted_ext_file(tmp_path):
    proc, _calls, tmp_files = run_install_dry(tmp_path)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    polluted = {k: v for k, v in tmp_files.items() if "install.sh:" in v or v.strip()}
    assert not polluted, "dry-run wrote ext file content (log line captured): %r" % polluted


@XF
def test_server_key_generated_without_passphrase(tmp_path):
    proc, _calls, _tmp = run_install_dry(tmp_path)
    lines = [ln for ln in proc.stdout.splitlines()
             if "openssl req" in ln and "server.key" in ln]
    assert lines, "no server key 'openssl req' step logged:\n" + proc.stdout
    assert all(("-noenc" in ln or "-nodes" in ln) for ln in lines), lines
