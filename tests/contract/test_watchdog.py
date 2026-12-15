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


# Task 08 (RV-26): the WATCHDOG.decide() model tests were removed with the
# unused Python model; see tests/review/test_rv_11_* for the shell watchdog.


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
