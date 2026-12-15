"""RV-28 (partial): config/logrotate.dockerctl was never delivered.

Correct behaviour: the logrotate config exists and covers the audit log.
"""

import pytest

from _rv_helpers import REPO_ROOT

XF = pytest.mark.xfail(
    strict=True,
    reason="RV-28: logrotate config missing -> docs/tasks/05-packaging-install-watchdog.md",
)


@XF
def test_logrotate_config_covers_audit_log():
    path = REPO_ROOT / "config" / "logrotate.dockerctl"
    assert path.is_file(), "config/logrotate.dockerctl missing"
    assert "/var/lib/dockerctl/audit" in path.read_text()
