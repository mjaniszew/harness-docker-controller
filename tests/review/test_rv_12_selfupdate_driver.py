"""RV-12: SelfUpdateDriver tags the wrong last-good image, has no health
polling, and double-prefixes ``docker`` on compose calls.

Correct behaviour: the RUNNING image is retagged as last-good; ``starting``
is polled until healthy; recorded argv never starts with ``docker``.
"""

import json

import pytest

XF = pytest.mark.xfail(
    strict=True,
    reason="RV-12: SelfUpdateDriver wrong last-good / no health poll -> docs/tasks/03-container-lifecycle-and-self-update.md",
)


class SmartRunner:
    def __init__(self, health=("healthy",)):
        self.calls = []
        self._health = list(health)

    def _status(self):
        return self._health.pop(0) if len(self._health) > 1 else self._health[0]

    def __call__(self, argv, timeout_s=None):
        argv = [str(t) for t in argv]
        self.calls.append(argv)
        if argv[:2] == ["image", "inspect"]:
            return (0, "sha256:abc\n", "")
        if argv[:1] == ["inspect"]:
            fmt = " ".join(argv)
            if "Config.Image" in fmt:
                return (0, "bob-the-agent:v1\n", "")
            if "Health" in fmt:
                return (0, self._status() + "\n", "")
            if "{{.Image}}" in fmt:
                return (0, "sha256:abc\n", "")
            return (0, json.dumps([{"Config": {"Image": "bob-the-agent:v1"},
                                    "Image": "sha256:abc",
                                    "State": {"Health": {"Status": self._status()}}}]), "")
        return (0, "", "")


def _driver(runner, tmp_path):
    from dockerctl.selfupdate import SelfUpdateDriver

    return SelfUpdateDriver(runner=runner, state_path=str(tmp_path / "last-good.jsonl"),
                            project_dir=str(tmp_path), compose_files=("compose.yaml",))


@XF
def test_running_image_is_tagged_last_good(tmp_path):
    r = SmartRunner()
    _driver(r, tmp_path).self_update("bob-the-agent:v2")
    tags = [c for c in r.calls if c[:1] == ["tag"]]
    assert tags and tags[0] == ["tag", "bob-the-agent:v1", "bob-the-agent:last-good"], r.calls


@XF
def test_starting_is_polled_until_healthy(tmp_path):
    r = SmartRunner(health=("starting", "starting", "healthy"))
    res = _driver(r, tmp_path).self_update("bob-the-agent:v2")
    assert res["rolled_back"] is False, (res, r.calls)


@XF
def test_compose_argv_has_no_docker_prefix(tmp_path):
    r = SmartRunner()
    _driver(r, tmp_path).self_update("bob-the-agent:v2")
    assert all(c[:1] != ["docker"] for c in r.calls), r.calls
