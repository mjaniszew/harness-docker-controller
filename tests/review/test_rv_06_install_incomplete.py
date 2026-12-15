"""RV-06: install.sh does not deploy what the unit and runbook expect.

Correct behaviour (observed via ``--dry-run`` log): code is copied into
/opt/dockerctl, the watchdog script + units and the confirm helper are
installed, and ca.crt is published into the tokens dir for agents.
"""

import re

import pytest

from _install_harness import run_install_dry

XF = pytest.mark.xfail(
    strict=True,
    reason="RV-06: install.sh incomplete -> docs/tasks/05-packaging-install-watchdog.md",
)


@pytest.fixture
def dry(tmp_path):
    proc, calls, _ = run_install_dry(tmp_path)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    return proc.stdout + "\n" + calls


@XF
def test_code_is_copied_to_opt(dry):
    copy_steps = []
    for ln in dry.splitlines():
        ln = re.sub(r"^install\.sh:\s*\+?\s*", "", ln)
        if re.search(r"(^|\s)(cp|rsync|install|tar)\s", ln) and "/opt/dockerctl" in ln:
            copy_steps.append(ln)
    assert copy_steps, "no step copies the code into /opt/dockerctl:\n" + dry


@XF
def test_watchdog_is_installed(dry):
    assert "/usr/local/bin/dockerctl-watchdog" in dry, dry
    assert "dockerctl-watchdog.timer" in dry, dry


@XF
def test_confirm_helper_is_installed(dry):
    assert "dockerctl-confirm" in dry, dry


@XF
def test_ca_crt_published_to_tokens_dir(dry):
    assert "tokens/ca.crt" in dry, dry
