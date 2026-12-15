"""RV-24: identity is a per-key hash, so token rotation orphans jobs.

Correct behaviour: the directory-sourced agent credential keeps a stable
identity across rotation (token -> token.grace + new token).
"""

import pytest



def test_rotated_token_keeps_identity(tmp_path):
    from dockerctl.auth import CredentialStore

    old, new = "a" * 64, "b" * 64
    (tmp_path / "token").write_text(old + "\n")
    store = CredentialStore([], None, str(tmp_path))
    before = store.authenticate(old)
    (tmp_path / "token.grace").write_text(old + "\n")
    (tmp_path / "token").write_text(new + "\n")
    store.reload()
    after = store.authenticate(new)
    assert before is not None and after == before, (before, after)


def test_job_owned_by_old_token_readable_after_rotation(tmp_path):
    from dockerctl.auth import CredentialStore
    from _rv_helpers import make_api

    old, new = "c" * 64, "d" * 64
    tokens = tmp_path / "tokens"
    tokens.mkdir()
    (tokens / "token").write_text(old + "\n")
    creds = CredentialStore([], None, str(tokens))
    api = make_api(tmp_path)
    api._register_job("job-1", "exec", "running", "bob-the-agent", creds.authenticate(old))
    (tokens / "token.grace").write_text(old + "\n")
    (tokens / "token").write_text(new + "\n")
    creds.reload()
    assert api._owned_job(creds.authenticate(new), "job-1") is not None
