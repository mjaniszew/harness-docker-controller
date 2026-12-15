"""RV-24: identity is a per-key hash, so token rotation orphans jobs.

Correct behaviour: the directory-sourced agent credential keeps a stable
identity across rotation (token -> token.grace + new token).
"""

import pytest

XF = pytest.mark.xfail(
    strict=True,
    reason="RV-24: identity not stable across token rotation -> docs/tasks/01-confirm-gate-hardening.md",
)


@XF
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
