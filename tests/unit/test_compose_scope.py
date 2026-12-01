"""P3 RED tests - compose scoping: parsing + network validation + pinning
+ dangerous classifier (matrix rows 8-11, 28; design SS8.4, SS8.6 (c/d), SS8.11).

Row 8: the dangerous classifier is a pure table (down=dangerous;
up-with-image=dangerous regardless of pull; build/up/restart/logs without
image are not).
Row 9: the action enum is enforced (invalid_argument on bogus actions).
Row 10: the project pin is enforced - project != bob-the-agent -> scope_denied;
the executor ALWAYS receives the pinned --project-directory (agent-supplied
paths never reach it); parsed compose networks / network_mode must resolve
within operable BEFORE the executor runs (scope_denied pre-executor).
Row 11: basename allowlist only; '/' or '..' in the path -> invalid_argument;
unlisted basename -> scope_denied.
"""

import os
import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from dockerctl.compose_scope import (  # noqa: E402
    ACTION_ENUM,
    ComposeScopeError,
    INVALID_COMPOSE_FILE,
    PROJECT_PIN,
    classify_action,
    validate_compose_file,
    validate_action,
    networks_within_operable,
    parse_compose_networks,
)

PINNED_DIR = "/host/opt/data/projects/bob-the-agent"
OPERABLE = ("bob-the-agent-network",)


def test_compose_project_pin_constant():
    """The pin is a module constant, not a per-request value: the executor
    can only ever see it (row 10)."""
    assert PROJECT_PIN == "bob-the-agent"
    assert PINNED_DIR.startswith("/")


def test_dangerous_classifier_table():
    """Row 8: classification is a pure table over (action, has_image)."""
    assert classify_action("down") == "dangerous"
    # any up CARRYING an image is dangerous regardless of pull (SS8.6 (c))
    assert classify_action("up", has_image=True) == "dangerous"
    assert classify_action("up", has_image=True, pull=True) == "dangerous"
    assert classify_action("up", has_image=False, pull=True) != "dangerous"
    assert classify_action("up", has_image=False) != "dangerous"
    assert classify_action("build") != "dangerous"
    assert classify_action("restart") != "dangerous"
    assert classify_action("logs") != "dangerous"


def test_compose_action_validation():
    """Row 9: bogus action -> invalid_argument via the module error
    taxonomy (the API maps ComposeScopeError codes 1:1)."""
    assert set(ACTION_ENUM) == {"build", "up", "down", "restart", "logs"}
    with pytest.raises(ComposeScopeError) as ei:
        validate_action("nuclear")
    assert ei.value.code == "invalid_argument"
    assert validate_action("down") in ACTION_ENUM


def test_compose_project_pin_enforced():
    """Row 10: agent-supplied project value != pin -> scope_denied."""
    with pytest.raises(ComposeScopeError) as ei:
        _validate_and_pin(project="evil-project")
    assert ei.value.code == "scope_denied"
    # the pinned value always passes
    assert _validate_and_pin(project="bob-the-agent") is True


def test_executor_receives_pinned_directory_only():
    """Row 10 (executor pinning): the composed docker-compose argv always
    carries --project-directory <PINNED>, never an agent value; the compose
    file is passed as BASENAMES joined under the pinned dir."""
    from dockerctl.compose_scope import compose_cli_argv

    argv = compose_cli_argv(action="up", compose_file="compose.yaml", pinned_dir=PINNED_DIR)
    assert "--project-directory" in argv
    idx = argv.index("--project-directory")
    assert argv[idx + 1] == PINNED_DIR
    assert "evil" not in " ".join(argv)
    # agent-supplied --project-directory can never override: no argv built
    # from agent input contains the flag twice or a foreign directory
    argv2 = compose_cli_argv(
        action="up", compose_file="compose.yaml", pinned_dir=PINNED_DIR,
        agent_project_dir="/tmp/evil",
    )
    assert argv2.count("--project-directory") == 1
    assert "/tmp/evil" not in argv2


def test_compose_file_allowlist():
    """Row 11: '/' or '..' anywhere -> invalid_argument; unlisted basename
    -> scope_denied; listed basename passes."""
    with pytest.raises(ComposeScopeError) as ei:
        validate_compose_file("../../evil.yaml", ["compose.yaml", "override.yaml"])
    assert ei.value.code == "invalid_argument"
    with pytest.raises(ComposeScopeError) as ei:
        validate_compose_file("sub/dir/compose.yaml", ["compose.yaml"])
    assert ei.value.code == "invalid_argument"
    with pytest.raises(ComposeScopeError) as ei:
        validate_compose_file("docker-compose.yml", ["compose.yaml", "override.yaml"])
    assert ei.value.code == "scope_denied"
    assert validate_compose_file("compose.yaml", ["compose.yaml", "override.yaml"]) == "compose.yaml"


def test_parse_compose_networks():
    """Parsing extracts top-level + service-level networks and the
    service-level network_mode from a compose mapping."""
    doc = {
        "services": {
            "agent": {
                "networks": ["bob-the-agent-network", "extra-net"],
                "network_mode": "container:other",
            },
            "svc2": {"networks": {"scoped-net": {"aliases": ["x"]}}},
        },
        "networks": {"extra-net": {"external": True}},
    }
    parsed = parse_compose_networks(doc)
    assert parsed["networks"] == {
        "bob-the-agent-network", "extra-net", "scoped-net",
    }
    assert parsed["network_modes"] == ["container:other"]
    # missing sections are tolerated (empty sets)
    empty = parse_compose_networks({})
    assert empty["networks"] == set()
    assert empty["network_modes"] == []


def test_compose_networks_within_operable():
    """Row 28: every parsed network name must resolve within operable;
    network_mode forms referencing containers/other scopes are refused
    pre-executor."""
    within = {
        "services": {"agent": {"networks": ["bob-the-agent-network"]}},
        "networks": {"bob-the-agent-network": {}},
    }
    assert networks_within_operable(parse_compose_networks(within), OPERABLE) is True
    outside = {
        "services": {"agent": {"networks": ["hostile-net"]}},
        "networks": {"hostile-net": {}},
    }
    with pytest.raises(ComposeScopeError) as ei:
        networks_within_operable(parse_compose_networks(outside), OPERABLE)
    assert ei.value.code == "scope_denied"
    with pytest.raises(ComposeScopeError) as ei:
        networks_within_operable(parse_compose_networks(outside), OPERABLE, action="up")
    assert ei.value.code == "scope_denied"  # up/deploy included (row 28)


def _validate_and_pin(project):
    # helper mirrors the API's per-request pin check (impl wires it)
    from dockerctl.compose_scope import enforce_project_pin
    enforce_project_pin(project)
    return True
