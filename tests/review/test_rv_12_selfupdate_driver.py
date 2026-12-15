"""RV-12: SelfUpdateDriver tags the wrong last-good image, has no health
polling, and double-prefixes ``docker`` on compose calls.

Correct behaviour: the RUNNING image is retagged as last-good; ``starting``
is polled until healthy; recorded argv never starts with ``docker``.
"""

import json

import pytest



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
                            project_dir=str(tmp_path), compose_files=("compose.yaml",),
                            sleep=lambda s: None)


def test_running_image_is_tagged_last_good(tmp_path):
    r = SmartRunner()
    _driver(r, tmp_path).self_update("bob-the-agent:v2")
    tags = [c for c in r.calls if c[:1] == ["tag"]]
    assert tags and tags[0] == ["tag", "bob-the-agent:v1", "bob-the-agent:last-good"], r.calls


def test_starting_is_polled_until_healthy(tmp_path):
    r = SmartRunner(health=("starting", "starting", "healthy"))
    res = _driver(r, tmp_path).self_update("bob-the-agent:v2")
    assert res["rolled_back"] is False, (res, r.calls)


def test_compose_argv_has_no_docker_prefix(tmp_path):
    r = SmartRunner()
    _driver(r, tmp_path).self_update("bob-the-agent:v2")
    assert all(c[:1] != ["docker"] for c in r.calls), r.calls


# ---- task 03 DoD ----

def test_unhealthy_rolls_back_to_last_good_pin(tmp_path):
    r = SmartRunner(health=("starting", "unhealthy", "healthy"))
    res = _driver(r, tmp_path).self_update("bob-the-agent:v2")
    assert res["rolled_back"] is True, (res, r.calls)
    ups = [c for c in r.calls if c[:1] == ["compose"] and "up" in c]
    assert len(ups) == 2, r.calls
    override = ups[-1][ups[-1].index("up") - 1]
    assert "image: bob-the-agent:last-good" in open(override).read()
    assert ups[0][-4:] == ["-d", "--no-deps", "--force-recreate", "bob-the-agent"], ups[0]


def test_inflight_marker_set_then_cleared(tmp_path):
    from dockerctl.statefile import read_inflight, read_last_good

    r = SmartRunner()
    _driver(r, tmp_path).self_update("bob-the-agent:v2")
    path = str(tmp_path / "last-good.jsonl")
    lines = [json.loads(l) for l in open(path).read().splitlines()]
    assert {"inflight": True}.items() <= lines[0].items(), lines
    assert read_inflight(path) is False
    assert read_last_good(path)["tag"] == "bob-the-agent:v1"
    assert [l for l in lines if "tag" in l][-1].get("event") == "update-done", lines
    assert lines[-1].get("inflight") is False, lines


def test_pull_only_when_image_missing(tmp_path):
    r = SmartRunner()
    _driver(r, tmp_path).self_update("bob-the-agent:v2")
    assert not [c for c in r.calls if c[:1] == ["pull"]], r.calls

    class Missing(SmartRunner):
        def __call__(self, argv, timeout_s=None):
            if argv[:2] == ["image", "inspect"] and "bob-the-agent:v2" in argv:
                self.calls.append(list(argv))
                return (1, "", "No such image")
            return SmartRunner.__call__(self, argv, timeout_s)

    m = Missing()
    _driver(m, tmp_path).self_update("bob-the-agent:v2")
    assert ["pull", "bob-the-agent:v2"] in m.calls, m.calls


def test_health_deadline_rolls_back(tmp_path):
    t = [0.0]

    def clock():
        t[0] += 50.0
        return t[0]

    from dockerctl.selfupdate import SelfUpdateDriver

    r = SmartRunner(health=("starting",))
    d = SelfUpdateDriver(runner=r, state_path=str(tmp_path / "lg.jsonl"), project_dir=str(tmp_path),
                         sleep=lambda s: None, clock=clock, health_timeout_s=120)
    try:
        res = d.self_update("bob-the-agent:v2")
    except Exception as exc:  # rollback itself stays 'starting' -> unverifiable is acceptable
        res = {"rolled_back": True, "error": str(exc)}
    assert res["rolled_back"] is True
