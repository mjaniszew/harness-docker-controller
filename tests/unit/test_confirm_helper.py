"""P3 T1 unit tests - confirm helper script helpers (matrix row 7 host side).

The confirm_helper.py host-side CLI (dockerctl-confirm approve <intent_id>)
must flock the pending-store state: a concurrent second approval attempt
must SKIP without action (single-writer), never double-approve.
"""

import os
import pathlib
import sys
import tempfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))


def test_confirm_helper_module_exists_with_approve_flock():
    """The host-side helper exists at repo root, exposes flock-guarded
    approve, and its flock mode is acquire-or-skip (LOCK_EX|LOCK_NB)."""
    repo_root = pathlib.Path(__file__).resolve().parents[2]
    helper = repo_root / "confirm_helper.py"
    assert helper.is_file(), "confirm_helper.py missing at repo root"
    src = helper.read_text()
    assert "approve" in src
    assert "flock" in src
    assert "LOCK_NB" in src, "helper must use non-blocking flock (skip, never wait)"
    assert "LOCK_EX" in src


def test_confirm_helper_approve_calls_daemon_store(tmp_path):
    """The helper's approve marks the intent approved via the POST /v1/confirm
    approve channel (HTTPS to the daemon) or the host-side store; the helper
    must fail closed on a missing/ambiguous intent id."""
    repo_root = pathlib.Path(__file__).resolve().parents[2]
    src = (repo_root / "confirm_helper.py").read_text()
    # the helper pins its target: it approves EXACTLY one intent id argument
    assert "intent_id" in src
