"""RV-21: the shell deny set is bypassable by path or wrapper.

Correct behaviour: ``validate_argv`` denies shells by basename and through
the env/busybox/nice wrappers even with no rules configured.
"""

import pytest

XF = pytest.mark.xfail(
    strict=True,
    reason="RV-21: shell deny bypass via path/wrapper -> docs/tasks/07-compose-and-argv-policy-hardening.md",
)


@XF
@pytest.mark.parametrize("argv", [
    ["/bin/sh", "-c", "id"],
    ["/usr/bin/bash", "-c", "id"],
    ["env", "sh", "-c", "id"],
    ["busybox", "sh"],
    ["nice", "bash"],
], ids=["abs-sh", "abs-bash", "env-sh", "busybox-sh", "nice-bash"])
def test_shell_bypass_is_denied(argv):
    from dockerctl.config import ArgvRuleError, ArgvRules, validate_argv

    with pytest.raises(ArgvRuleError):
        validate_argv(argv, ArgvRules())
