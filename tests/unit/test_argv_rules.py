# WP1 RED tests: plan §6 P2 matrix rows 1-5 (argv rule validation).
#
# Binding contract pinned here (WP2 implements):
#   - dockerctl.config.ArgvRuleError (Exception)
#   - dockerctl.config.build_argv_rules(parser_section_dict)
#       -> object with `.exact` (list of token-lists) and `.prefix` (list of
#          argv[0] tokens); multi-entry values are newline-separated strings.
#   - dockerctl.config.validate_argv(argv, argv_rules, *, endpoint)
#       -> None on OK, raises ArgvRuleError on violation; endpoint is an
#          optional keyword (e.g. "/v1/exec", "/v1/run").
#
# Repo convention: imports of dockerctl symbols live INSIDE the test
# functions so collection succeeds and each test fails individually (RED).

import pytest

METACHARS = [";", "&", "|", "`", "$", "(", ")", "<", ">", "\n"]

# Default-exec deny set (built-in, independent of configured rules).
DEFAULT_DENY_SHELLS = [
    "sh", "bash", "dash", "ash", "zsh", "ksh", "csh", "tcsh", "su", "sudo",
]


def test_build_argv_rules_shape_exact_and_prefix_lists():
    # Spec WP1 line 23: build_argv_rules({"exact": "...", "prefix": "..."})
    # -> object with .exact list-of-lists and .prefix list-of-strings.
    from dockerctl.config import build_argv_rules

    rules = build_argv_rules({"exact": "cat /etc/os-release", "prefix": "pytest"})
    assert list(rules.exact) == [["cat", "/etc/os-release"]]
    assert list(rules.prefix) == ["pytest"]

    # Multi-entry parser values are newline separated (mirrors the ini keys).
    multi = build_argv_rules(
        {"exact": "cat /etc/os-release\necho hello", "prefix": "pytest\nls"}
    )
    assert list(multi.exact) == [["cat", "/etc/os-release"], ["echo", "hello"]]
    assert list(multi.prefix) == ["pytest", "ls"]


def test_row1_argv_exact_allow():
    # Row 1: exact-listed argv ["cat", "/etc/os-release"] accepted when the
    # rules carry the exact entry `cat /etc/os-release`.
    from dockerctl.config import build_argv_rules, validate_argv

    rules = build_argv_rules({"exact": "cat /etc/os-release"})
    assert validate_argv(["cat", "/etc/os-release"], rules) is None
    # endpoint keyword form (contract signature validate_argv(argv, rules, *, endpoint))
    assert validate_argv(["cat", "/etc/os-release"], rules, endpoint="/v1/exec") is None


def test_row2_argv_prefix_allow():
    # Row 2: ["pytest", "tests/"] accepted via prefix rule `pytest` — argv[0]
    # equals the rule token, remainder are free arguments.
    from dockerctl.config import build_argv_rules, validate_argv

    rules = build_argv_rules({"prefix": "pytest"})
    assert validate_argv(["pytest", "tests/"], rules) is None
    # zero-remainder form must also be accepted
    assert validate_argv(["pytest"], rules) is None


def test_row3_argv_anchor_rejects_substring():
    # Row 3: ["rmdir"] REJECTED even though `rm` is a listed rule — the rule
    # token must FULLY match argv[0] (no substring/prefix collision).
    from dockerctl.config import ArgvRuleError, build_argv_rules, validate_argv

    rules = build_argv_rules({"prefix": "rm"})
    assert validate_argv(["rm", "-rf", "/tmp/x"], rules) is None
    with pytest.raises(ArgvRuleError):
        validate_argv(["rmdir"], rules)


@pytest.mark.parametrize("char", METACHARS)
def test_row4_argv_rejects_metacharacters(char):
    # Row 4 (task 07, RV-21 - intentional change): metacharacters
    # ; & | ` $ ( ) < > \n are rejected in argv[0] only, regardless of rules.
    # docker exec never runs a shell, so later tokens are inert data and
    # legitimate (grep 'a|b'). Applies to /v1/exec and /v1/run argv alike.
    from dockerctl.config import ArgvRuleError, build_argv_rules, validate_argv

    rules = build_argv_rules({"prefix": "ls\nl%ss" % char})
    with pytest.raises(ArgvRuleError):
        validate_argv(["l%ss" % char], rules)
    with pytest.raises(ArgvRuleError):
        validate_argv(["l%ss" % char, "x"], rules, endpoint="/v1/run")
    assert validate_argv(["ls", "a%sb" % char], rules) is None
    assert validate_argv(["ls", "x", "y%s" % char], rules, endpoint="/v1/run") is None


def test_row5_argv_rejects_non_list():
    # Row 5: argv as a raw string ("ls /") or carrying non-string elements is
    # rejected (ArgvRuleError at unit level; invalid_argument is the API map).
    from dockerctl.config import ArgvRuleError, build_argv_rules, validate_argv

    rules = build_argv_rules({})
    for bad in ["ls /", 42, ["ls", 42], ["ls", None], ["ls", "ok", 3.5]]:
        with pytest.raises(ArgvRuleError):
            validate_argv(bad, rules)


@pytest.mark.parametrize("shell", DEFAULT_DENY_SHELLS)
def test_row5_default_deny_shell_binaries(shell):
    # Row 5: the DEFAULT deny set contains the shell/su binaries — even a
    # prefix rule that would nominally allow argv[0]=<shell> must lose to the
    # built-in deny set (sh -c shapes included).
    from dockerctl.config import ArgvRuleError, build_argv_rules, validate_argv

    rules = build_argv_rules({"prefix": shell})
    with pytest.raises(ArgvRuleError):
        validate_argv([shell, "-c", "echo hi"], rules)
    with pytest.raises(ArgvRuleError):
        validate_argv([shell], rules)
