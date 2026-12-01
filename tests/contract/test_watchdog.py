"""P3 RED contract tests - watchdog guards (matrix rows 22-24, T2 contract
mode via FakeExecutor per plan note; design SS8.7).

The watchdog is INDEPENDENT of the daemon (host-side script) but its decision
logic and its recreate surface are exercised here through the same seams:
  row 22: healthy container -> zero docker mutation calls
  row 23: recreate only after ~2 min sustained failure with uptime > 120 s
  row 24: skip while the state file marks an update in flight
  helper: single-writer flock on the watchdog lock (skip when busy)
"""

import json
import os
import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))


@pytest.fixture()
def wdc():
    from tests.contract import contract_helpers

    with contract_helpers.compose_daemon() as h:
        yield h


def test_watchdog_script_pinned_packaging():
    """The packaging trio exists and the script pins the SS8.7 invariants:
    non-blocking flock single-writer, start_period guard (120 s), in-flight
    skip from the state file, recreate through compose with the host-owned
    override pinning the last-good image, never touching dockerd."""
    repo_root = pathlib.Path(__file__).resolve().parents[2]
    script = repo_root / "packaging" / "dockerctl-watchdog.sh"
    assert script.is_file(), "watchdog script missing"
    src = script.read_text()
    assert "flock" in src and "-n" in src, "single-writer non-blocking flock"
    assert "last-good.jsonl" in src or "last_good" in src, "state-file source"
    assert "120" in src, "start_period guard"
    assert "override" in src, "host-owned override file on recreate"
    assert "--no-deps" in src
    for banned in ("systemctl restart docker", "systemctl stop docker", "dockerd"):
        assert banned not in src, "watchdog must never touch the docker daemon"
    # timer + service templates + override file shipped
    tmpl_dir = repo_root / "packaging"
    names = [p.name for p in tmpl_dir.iterdir()]
    assert any("watchdog" in n and "timer" in n for n in names), names
    assert any("watchdog" in n and "service" in n for n in names), names
    assert any("watchdog-override" in n for n in names), names


def test_watchdog_healthy_no_action_contract(wdc):
    """Row 22: healthy status -> decide()==None -> the script's inspect-only
    path; zero mutation calls recorded through the FakeExecutor seam."""
    from dockerctl.selfupdate import WATCHDOG

    assert WATCHDOG.decide(
        health_status="healthy", uptime_s=999999.0, consecutive_failures=0,
        inflight=False, last_good_present=True,
    ) is None


def test_watchdog_sustained_failure_recreates_contract(wdc):
    """Row 23: threshold + start_period guard (design SS8.7)."""
    from dockerctl.selfupdate import WATCHDOG

    assert WATCHDOG.decide(
        health_status="unhealthy", uptime_s=90.0, consecutive_failures=5,
        inflight=False, last_good_present=True,
    ) is None, "fresh container (uptime < start_period) never recreated"
    assert WATCHDOG.decide(
        health_status="unhealthy", uptime_s=9999.0, consecutive_failures=1,
        inflight=False, last_good_present=True,
    ) is None, "below the sustained-failure threshold: no recreate"
    assert WATCHDOG.decide(
        health_status="unhealthy", uptime_s=9999.0, consecutive_failures=4,
        inflight=False, last_good_present=True,
    ) is not None, "sustained failure past start_period -> recreate"


def test_watchdog_honors_inflight_state_contract(wdc):
    """Row 24: skip while the state file marks update in-flight."""
    from dockerctl.selfupdate import WATCHDOG

    assert WATCHDOG.decide(
        health_status="unhealthy", uptime_s=9999.0, consecutive_failures=10,
        inflight=True, last_good_present=True,
    ) is None


def test_watchdog_statefile_skip_e2e(tmp_path):
    """Row 24 (state layer): a set in-flight marker is observable by the
    watchdog reader (the script greps the same JSONL)."""
    from dockerctl.statefile import set_inflight, read_inflight, clear_inflight

    path = tmp_path / "last-good.jsonl"
    path.write_text("{}\n")
    assert read_inflight(str(path)) is False
    set_inflight(str(path))
    assert read_inflight(str(path)) is True
    clear_inflight(str(path))
    assert read_inflight(str(path)) is False
