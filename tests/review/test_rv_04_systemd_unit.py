"""RV-04: the daemon unit forbids AF_UNIX and leaves HOME read-only.

Correct behaviour: RestrictAddressFamilies includes AF_UNIX, and HOME or
DOCKER_CONFIG points into a writable path (ReadWritePaths / StateDirectory).
"""

import pytest

from _rv_helpers import REPO_ROOT

XF = pytest.mark.xfail(
    strict=True,
    reason="RV-04: unit blocks AF_UNIX / HOME read-only -> docs/tasks/05-packaging-install-watchdog.md",
)

UNIT = REPO_ROOT / "packaging" / "dockerctl.service.template"


def _directives():
    out = {}
    for line in UNIT.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith(("#", ";", "[")) or "=" not in line:
            continue
        key, _, value = line.partition("=")
        out.setdefault(key.strip(), []).append(value.strip())
    return out


@XF
def test_unit_allows_af_unix_for_docker_socket():
    families = " ".join(_directives().get("RestrictAddressFamilies", [])).split()
    assert "AF_UNIX" in families, families


@XF
def test_unit_sets_writable_home_or_docker_config():
    d = _directives()
    writable = " ".join(d.get("ReadWritePaths", [])).split()
    writable += ["/var/lib/" + s for s in " ".join(d.get("StateDirectory", [])).split()]
    envs = {}
    for value in d.get("Environment", []):
        for item in value.split():
            k, _, v = item.strip('"').partition("=")
            envs[k] = v
    targets = [envs[k] for k in ("HOME", "DOCKER_CONFIG") if k in envs]
    assert targets, "neither HOME nor DOCKER_CONFIG is set in the unit: %r" % envs
    assert all(any(t == w or t.startswith(w.rstrip("/") + "/") for w in writable)
               for t in targets), (targets, writable)
