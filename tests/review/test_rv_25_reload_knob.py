"""RV-25 (subset): the auth reload interval reuses networks.cache_refresh_s.

Correct behaviour: ``[auth] reload_s`` is a declared, loadable knob.
"""

import pytest

XF = pytest.mark.xfail(
    strict=True,
    reason="RV-25: no [auth] reload_s knob -> docs/tasks/08-test-hygiene-and-cleanup.md",
)

INI = (
    "[server]\nlisten_port = 8443\n\n"
    "[networks]\naccept_from = testnet\noperable = testnet\n\n"
    "[auth]\nboot_fail_closed = true\nreload_s = 7\n\n"
    "[limits]\n"
)


@XF
def test_auth_reload_s_is_a_config_key(tmp_path):
    from dockerctl.config import load_config

    p = tmp_path / "d.ini"
    p.write_text(INI)
    cfg = load_config(str(p))
    assert getattr(cfg.auth, "reload_s", None) == 7
