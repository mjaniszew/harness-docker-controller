"""RV-07: the host approve CLI cannot reach or authenticate to the daemon.

Correct behaviour (preferred target from CODE-REVIEW): ``approve()`` marks
the intent approved directly in the IntentStore under ``[server] state_dir``
with no network call; ``reject`` is implemented; stderr has real newlines.
"""

import urllib.request

import pytest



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
    store = IntentStore(str(state / "confirm"))
    intent = store.create_intent("compose.down", {"action": "down"})
    return confirm_helper, store, intent["intent_id"], str(ini), calls


def test_approve_writes_store_without_network(setup):
    helper, store, intent_id, ini, calls = setup
    ok, detail = helper.approve(intent_id, config_path=ini)
    assert ok, detail
    assert calls == [], "approve() made a network call"
    assert store.issue_token(intent_id) is not None, "intent not approved in the store"


def test_reject_action_is_supported(setup, capsys):
    helper, store, intent_id, ini, _calls = setup
    try:
        rc = helper.main(["reject", intent_id, "--config", ini])
    except SystemExit as exc:
        rc = exc.code
    assert rc == 0, capsys.readouterr().err


def test_stderr_messages_use_real_newlines(setup, capsys):
    helper, _store, intent_id, ini, _calls = setup
    try:
        helper.main(["approve", intent_id, "--config", ini])
    except SystemExit:
        pass
    err = capsys.readouterr().err
    assert "\\n" not in err, "literal backslash-n in helper output: %r" % err


def test_reject_blocks_token_issue(setup):
    helper, store, intent_id, ini, _calls = setup
    assert helper.main(["reject", intent_id, "--config", ini]) == 0
    assert store.issue_token(intent_id) is None
    # a rejected intent can no longer be approved either
    assert helper.main(["approve", intent_id, "--config", ini]) == 2


def test_list_shows_pending_intent_with_payload(setup, capsys):
    helper, _store, intent_id, ini, _calls = setup
    assert helper.main(["list", "--config", ini]) == 0
    out = capsys.readouterr().out
    assert intent_id in out and "compose.down" in out and '"action"' in out, out


def test_state_dir_flag_overrides_config(tmp_path, monkeypatch):
    import confirm_helper
    from dockerctl.gate import IntentStore

    other = tmp_path / "other-state"
    store = IntentStore(str(other / "confirm"))
    intent_id = store.create_intent("compose.down", {"action": "down"})["intent_id"]
    ini = tmp_path / "x.ini"
    ini.write_text("[server]\nstate_dir = %s\n" % (tmp_path / "wrong"))
    rc = confirm_helper.main(["approve", intent_id, "--config", str(ini), "--state-dir", str(other)])
    assert rc == 0
    assert store.issue_token(intent_id) is not None


def test_unknown_intent_approve_exits_2(setup):
    helper, _store, _intent_id, ini, _calls = setup
    assert helper.main(["approve", "int-nope", "--config", ini]) == 2


def test_helper_has_no_network_code():
    import pathlib as _p
    src = (_p.Path(__file__).resolve().parents[2] / "confirm_helper.py").read_text()
    for banned in ("urllib", "http.client", "ssl", "socket"):
        assert "import %s" % banned not in src, banned
