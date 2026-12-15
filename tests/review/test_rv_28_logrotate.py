"""RV-28 (partial): config/logrotate.dockerctl was never delivered.

Correct behaviour: the logrotate config exists and covers the audit log.
"""

import pytest

from _rv_helpers import REPO_ROOT



def test_logrotate_config_covers_audit_log():
    path = REPO_ROOT / "config" / "logrotate.dockerctl"
    assert path.is_file(), "config/logrotate.dockerctl missing"
    assert "/var/lib/dockerctl/audit" in path.read_text()


def test_logrotate_covers_confirm_and_incidents_with_create():
    text = (REPO_ROOT / "config" / "logrotate.dockerctl").read_text()
    for path in ("/var/lib/dockerctl/confirm/", "/var/lib/dockerctl/watchdog/incidents.jsonl"):
        assert path in text, path
    assert "create 0640" in text and "copytruncate" not in text
