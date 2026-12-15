"""RV-21: the shell deny set is bypassable by path or wrapper.

Correct behaviour: ``validate_argv`` denies shells by basename and through
the env/busybox/nice wrappers even with no rules configured.
"""

import pytest



@pytest.mark.parametrize("argv", [
    ["/bin/sh", "-c", "id"],
    ["/usr/bin/bash", "-c", "id"],
    ["env", "sh", "-c", "id"],
    ["busybox", "sh"],
    ["nice", "bash"],
    ["/usr/bin/env", "python3"],
    ["timeout", "5", "sh"],
    ["xargs", "rm"],
    ["nsenter", "-t", "1", "-m"],
], ids=["abs-sh", "abs-bash", "env-sh", "busybox-sh", "nice-bash", "abs-env", "timeout",
        "xargs", "nsenter"])
def test_shell_bypass_is_denied(argv):
    from dockerctl.config import ArgvRuleError, ArgvRules, validate_argv

    permissive = ArgvRules(prefix=[argv[0], "env", "busybox", "nice", "timeout", "xargs", "nsenter"])
    with pytest.raises(ArgvRuleError):
        validate_argv(argv, permissive)


# ---- task 07 DoD: default deny, metachar on argv[0] only, bind_allow config ----

def test_no_rules_configured_is_default_deny():
    from dockerctl.config import ArgvRuleError, ArgvRules, validate_argv

    for rules in (ArgvRules(), None):
        with pytest.raises(ArgvRuleError, match="default deny"):
            validate_argv(["ls"], rules)


@pytest.mark.parametrize("argv", [
    ["grep", "a|b", "f"],
    ["python", "-c", "print(1); print(2)"],
    ["echo", "$HOME", "`x`", "a > b"],
])
def test_metacharacters_allowed_after_argv0(argv):
    from dockerctl.config import ArgvRules, validate_argv

    assert validate_argv(argv, ArgvRules(prefix=["grep", "python", "echo"])) is None


@pytest.mark.parametrize("argv0", ["ls;id", "l|s", "$(id)", "ls\nid".replace("\\n", "\n")])
def test_metacharacters_in_argv0_still_denied(argv0):
    from dockerctl.config import ArgvRuleError, ArgvRules, validate_argv

    with pytest.raises(ArgvRuleError):
        validate_argv([argv0], ArgvRules(prefix=[argv0]))


def _ini(tmp_path, compose_lines):
    p = tmp_path / "d.ini"
    p.write_text("[server]\nlisten_port = 8443\n\n[networks]\naccept_from = t\noperable = t\n\n"
                 "[auth]\n\n[limits]\n\n[compose]\npinned_project_dir = /opt/p\n" + compose_lines)
    return str(p)


def test_compose_bind_allow_parsed(tmp_path):
    from dockerctl.config import load_config

    cfg = load_config(_ini(tmp_path, "bind_allow = ./data\n    /srv/agent-workspace\n"))
    assert cfg.compose.bind_allow == ["./data", "/srv/agent-workspace"]
    assert load_config(_ini(tmp_path, "")).compose.bind_allow == []


@pytest.mark.parametrize("entry", ["/", "/etc", "/etc/x", "/var/run", "/var/lib/docker/volumes",
                                   "/run", "/proc", "./../..", "/opt/p/docker.sock"])
def test_compose_bind_allow_rejects_dangerous_entries(tmp_path, entry):
    from dockerctl.config import ConfigError, load_config

    with pytest.raises(ConfigError):
        load_config(_ini(tmp_path, "bind_allow = %s\n" % entry))
