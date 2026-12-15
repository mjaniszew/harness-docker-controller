import pathlib

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
EXAMPLE_INI = REPO_ROOT / "config" / "dockerctl.example.ini"

BASE_INI = (
    "[server]\n"
    "listen_port = 8443\n"
    "\n"
    "[networks]\n"
    "accept_from = testnet\n"
    "operable = testnet\n"
    "\n"
    "[auth]\n"
    "boot_fail_closed = true\n"
    "\n"
    "[limits]\n"
    "exec_start_per_min = 30\n"
    "\n"
)

MINIMAL_INI = (
    "[server]\n"
    "listen_port = 9999\n"
    "\n"
    "[networks]\n"
    "accept_from = alpha,bravo\n"
    "operable = alpha\n"
    "\n"
    "[auth]\n"
    "\n"
    "[limits]\n"
)


def write_ini(directory, name, text):
    p = pathlib.Path(directory) / name
    p.write_text(text)
    return str(p)


def test_config_loads_valid_ini(tmp_path):
    from dockerctl.config import ConfigError, load_config

    cfg = load_config(str(EXAMPLE_INI))
    assert cfg.server.listen_port == 8443
    assert cfg.server.allow_loopback is False
    assert cfg.networks.accept_from == ["bob-the-agent-network"]
    assert cfg.networks.operable == ["bob-the-agent-network"]
    assert cfg.networks.cache_refresh_s == 15
    assert cfg.networks.refresh_on_miss is True
    assert cfg.auth.boot_fail_closed is True
    assert cfg.limits.exec_start_per_min == 30
    assert cfg.limits.concurrent_execs == 4
    assert cfg.limits.ring_buffer_bytes == 5242880

    cfg2 = load_config(write_ini(tmp_path, "minimal.ini", MINIMAL_INI))
    assert cfg2.server.listen_port == 9999
    assert cfg2.server.allow_loopback is False
    assert cfg2.server.state_dir == "/var/lib/dockerctl"
    assert cfg2.server.cert_file == "/var/lib/dockerctl/server.crt"
    assert cfg2.server.key_file == "/var/lib/dockerctl/server.key"
    assert cfg2.networks.accept_from == ["alpha", "bravo"]
    assert cfg2.networks.operable == ["alpha"]
    assert cfg2.networks.cache_refresh_s == 15
    assert cfg2.networks.refresh_on_miss is True
    assert cfg2.auth.keys == []
    assert cfg2.auth.keys_file is None
    assert cfg2.auth.boot_fail_closed is True
    assert cfg2.auth.token_dir == "/var/lib/dockerctl/tokens"
    assert cfg2.limits.compose_ops_per_min == 2
    assert cfg2.limits.control_ops_per_min == 60
    assert cfg2.limits.ring_buffer_bytes == 5242880
    assert cfg2.limits.total_buffered_bytes == 33554432
    assert cfg2.limits.logs_tail_default == 200
    assert cfg2.limits.logs_tail_max == 1000
    assert cfg2.limits.follow_timeout_s == 60

    unknown_key = write_ini(
        tmp_path,
        "unknown-key.ini",
        BASE_INI.replace(
            "[server]\nlisten_port = 8443\n",
            "[server]\nlisten_port = 8443\nbogus_key = 1\n",
        ),
    )
    with pytest.raises(ConfigError):
        load_config(unknown_key)

    unknown_section = BASE_INI + "\n[bogus]\nwhatever = 1\n"
    unknown_section_path = write_ini(tmp_path, "unknown-section.ini", unknown_section)
    with pytest.raises(ConfigError):
        load_config(unknown_section_path)


def test_config_rejects_bad_regex(tmp_path, caplog):
    import logging

    from dockerctl.config import ConfigError, load_config

    containers_ini = (
        "[server]\n"
        "listen_port = 8443\n"
        "\n"
        "[networks]\n"
        "accept_from = testnet\n"
        "operable = testnet\n"
        "\n"
        "[auth]\n"
        "boot_fail_closed = true\n"
        "\n"
        "[limits]\n"
        "exec_start_per_min = 30\n"
        "\n"
    )

    p_valid = write_ini(
        tmp_path, "valid-containers.ini", containers_ini + "[containers]\nbob-the-agent = ^bob-the-agent$\n"
    )
    cfg = load_config(p_valid)
    assert cfg.containers == {"bob-the-agent": "^bob-the-agent$"}

    with pytest.raises(ConfigError) as ei:
        load_config(
            write_ini(
                tmp_path,
                "unclosed.ini",
                containers_ini + "[containers]\nbob-the-agent = (unclosed\n",
            )
        )
    assert "bob-the-agent" in str(ei.value)

    with pytest.raises(ConfigError) as ei:
        load_config(
            write_ini(
                tmp_path,
                "unanchored.ini",
                containers_ini + "[containers]\nbob-the-agent = bob-the-agent\n",
            )
        )
    assert "bob-the-agent" in str(ei.value)
    assert "anchor" in str(ei.value).lower()

    empty_accept = (
        "[server]\n"
        "listen_port = 8443\n"
        "\n"
        "[networks]\n"
        "accept_from =\n"
        "operable = testnet\n"
        "\n"
        "[auth]\n"
        "\n"
        "[limits]\n"
    )
    with pytest.raises(ConfigError):
        load_config(write_ini(tmp_path, "empty-accept.ini", empty_accept))

    missing_networks = (
        "[server]\n"
        "listen_port = 8443\n"
        "\n"
        "[auth]\n"
        "\n"
        "[limits]\n"
    )
    with pytest.raises(ConfigError):
        load_config(write_ini(tmp_path, "missing-networks.ini", missing_networks))

    missing_operable = (
        "[server]\n"
        "listen_port = 8443\n"
        "\n"
        "[networks]\n"
        "accept_from = testnet\n"
        "\n"
        "[auth]\n"
        "\n"
        "[limits]\n"
    )
    with pytest.raises(ConfigError):
        load_config(write_ini(tmp_path, "missing-operable.ini", missing_operable))

    outside_ini = (
        "[server]\n"
        "listen_port = 8443\n"
        "\n"
        "[networks]\n"
        "accept_from = testnet\n"
        "operable = extra-net\n"
        "\n"
        "[auth]\n"
        "\n"
        "[limits]\n"
    )
    p_outside = write_ini(tmp_path, "outside-operable.ini", outside_ini)
    with caplog.at_level(logging.WARNING, logger="dockerctl"):
        cfg_outside = load_config(p_outside)
    assert cfg_outside.networks.operable == ["extra-net"]
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING and "operable" in r.getMessage().lower()]
    assert warnings


# ---- task 02: optional [run] section (limits for /v1/run containers) ----

def test_run_section_defaults_when_absent(tmp_path):
    from dockerctl.config import load_config

    cfg = load_config(write_ini(tmp_path, "norun.ini", MINIMAL_INI))
    assert (cfg.run.memory, cfg.run.cpus, cfg.run.pids_limit, cfg.run.read_only) == ("512m", "1.0", 256, False)


def test_run_section_parsed(tmp_path):
    from dockerctl.config import load_config

    ini = MINIMAL_INI + "\n[run]\nmemory = 64m\ncpus = 0.5\npids_limit = 32\nread_only = true\n"
    cfg = load_config(write_ini(tmp_path, "run.ini", ini))
    assert (cfg.run.memory, cfg.run.cpus, cfg.run.pids_limit, cfg.run.read_only) == ("64m", "0.5", 32, True)


@pytest.mark.parametrize("line", [
    "memory = lots", "cpus = -1", "cpus = abc", "pids_limit = 0", "read_only = maybe", "max_ttl_s = 5",
])
def test_run_section_rejects_bad_values(tmp_path, line):
    from dockerctl.config import ConfigError, load_config

    with pytest.raises(ConfigError):
        load_config(write_ini(tmp_path, "bad.ini", MINIMAL_INI + "\n[run]\n" + line + "\n"))
