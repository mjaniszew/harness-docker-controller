"""P3 T3 scaffolds - compose lifecycle / self-update rollback drill /
watchdog dry-run (matrix rows 25-27).

USER-RUN-ON-HOST (T3): these require a real docker engine + the pinned compose
project on the host; they CANNOT run in-container and are NEVER faked here.
The P3 contract/unit suites never import this module's bodies in CI.

TODO(T3 user): run tests/integration/run_integration.sh on the host after
install; the checks below are intentionally pytest.skip placeholders.
"""

import os
import pathlib
import sys

import pytest

pytestmark = pytest.mark.skip(reason="T3 user-run-on-host (rows 25-27); never faked in CI")


def test_int_compose_up_down_real_project():
    """Row 25: up/down on the real project completes; stack healthy after."""
    pytest.fail("T3 TODO: run on the host (real compose lifecycle up + down)")


def test_int_selfupdate_rollback_drill():
    """Row 26: supervised self-update drill with a deliberately failing
    healthcheck -> automatic rollback to last-good; stack survives."""
    pytest.fail("T3 TODO: run on the host (rollback drill, no-brick proof)")


def test_int_watchdog_dryrun():
    """Row 27: watchdog timer fires; dry-run incident/inspections observed
    in journald; no unintended recreate."""
    pytest.fail("T3 TODO: run on the host (watchdog dry-run + journald)")
