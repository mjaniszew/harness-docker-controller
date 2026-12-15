"""RV-07: the host approve CLI cannot reach or authenticate to the daemon.

Correct behaviour (preferred target from CODE-REVIEW): ``approve()`` marks
the intent approved directly in the IntentStore under ``[server] state_dir``
with no network call; ``reject`` is implemented; stderr has real newlines.
"""

import urllib.request

import pytest

XF = pytest.mark.xfail(
    strict=True,
    reason="RV-07: host approve CLI cannot reach/authenticate daemon -> docs/tasks/01-confirm-gate-hardening.md",
)


@pytest.fixture
def setup(tmp_path, monkeypatch):
    import confirm_helper
    from dockerctl.gate import IntentStore

    state = tmp_path / "state"
    state.mkdir()
    ini = tmp_path / "dockerctl.ini"
    ini.write_text("[server]\nlisten_port = 8443\nstate_dir = %s\n\n[auth]\n" % state)
    calls = []

    def _no_network(*a, **k):
        calls.append(a)
        raise OSError("network disabled in test")

    monkeypatch.setattr(urllib.request, "urlopen", _no_network)
    monkeypatch.setattr(confirm_helper.urllib.request, "urlopen", _no_network)
    store = IntentStore(str(state / "confirm"))
    intent = store.create_intent("compose.down", {"action": "down"})
    return confirm_helper, store, intent["intent_id"], str(ini), calls


@XF
def test_approve_writes_store_without_network(setup):
    helper, store, intent_id, ini, calls = setup
    ok, detail = helper.approve(intent_id, config_path=ini)
    assert ok, detail
    assert calls == [], "approve() made a network call"
    assert store.issue_token(intent_id) is not None, "intent not approved in the store"


@XF
def test_reject_action_is_supported(setup, capsys):
    helper, store, intent_id, ini, _calls = setup
    try:
        rc = helper.main(["reject", intent_id, "--config", ini])
    except SystemExit as exc:
        rc = exc.code
    assert rc == 0, capsys.readouterr().err


@XF
def test_stderr_messages_use_real_newlines(setup, capsys):
    helper, _store, intent_id, ini, _calls = setup
    try:
        helper.main(["approve", intent_id, "--config", ini])
    except SystemExit:
        pass
    err = capsys.readouterr().err
    assert "\\n" not in err, "literal backslash-n in helper output: %r" % err
