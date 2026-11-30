import hashlib
import pathlib

import pytest


def sha(s):
    return hashlib.sha256(s.encode()).hexdigest()


def write_file(path, content):
    p = pathlib.Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content)
    return str(p)


def test_auth_union_accepts_any_source(tmp_path):
    from dockerctl.auth import CredentialStore

    keys_file = write_file(tmp_path / "keys_file", "filekey1\nfilekey2\n")
    token_dir = tmp_path / "tokens"
    token_dir.mkdir()
    (token_dir / "token").write_text("dirkey\n")

    store = CredentialStore(["cfgkey1"], keys_file, str(token_dir))
    store.reload()

    assert store.authenticate("cfgkey1") == "config:" + sha("cfgkey1")
    assert store.authenticate("filekey2") == "file:" + sha("filekey2")
    assert store.authenticate("dirkey") == "dir:token:" + sha("dirkey")
    assert store.authenticate("filekey1") == "file:" + sha("filekey1")
    assert store.count() == 4

    prec_dir = tmp_path / "prec"
    prec_dir.mkdir()
    token_dir_b = prec_dir / "tokens"
    token_dir_b.mkdir()
    (token_dir_b / "token").write_text("dup1\ndup2\ndirkey\n")
    keys_file_b = prec_dir / "keys_file"
    keys_file_b.write_text("dup2\n")

    store_b = CredentialStore(["dup1"], str(keys_file_b), str(token_dir_b))
    store_b.reload()

    assert store_b.authenticate("dup1") == "config:" + sha("dup1")
    assert store_b.authenticate("dup2") == "file:" + sha("dup2")
    assert store_b.authenticate("dirkey") == "dir:token:" + sha("dirkey")
    assert store_b.count() == 3


def test_token_auth_grace_directory(tmp_path):
    from dockerctl.auth import CredentialStore

    token_dir = tmp_path / "tokens"
    token_dir.mkdir()
    (token_dir / "token").write_text("tokA\n")
    (token_dir / "token.grace").write_text("tokB\n")
    (token_dir / "token.new").write_text("tokC\n")

    store = CredentialStore([], None, str(token_dir))
    store.reload()

    assert store.authenticate("tokB") == "dir:token.grace:" + sha("tokB")
    assert store.authenticate("tokC") is None
    assert store.count() == 2

    (token_dir / "token.grace").unlink()
    store.reload()

    assert store.authenticate("tokB") is None
    assert store.authenticate("tokA") == "dir:token:" + sha("tokA")
    assert store.count() == 1


def test_token_auth_rejects_garbage(tmp_path):
    from dockerctl.auth import CredentialStore

    real_key = f"{0xad:064x}"
    wrong_key = f"{0xae:064x}"

    d1 = tmp_path / "g1"
    (d1 / "tokens").mkdir(parents=True)
    (d1 / "tokens" / "token").write_text("   \n")
    keys_file = d1 / "keys_file"
    keys_file.write_text(real_key + "\n")

    store = CredentialStore([], str(keys_file), str(d1 / "tokens"))
    store.reload()

    assert store.authenticate(None) is None
    assert store.authenticate("") is None
    assert store.authenticate("no-such-key") is None
    assert store.authenticate(wrong_key) is None
    assert store.authenticate("   ") is None
    assert store.authenticate(real_key) == "file:" + sha(real_key)
    assert store.count() == 1

    d2 = tmp_path / "g2"
    (d2 / "tokens").mkdir(parents=True)
    (d2 / "tokens" / "token").write_text("   \n")

    store2 = CredentialStore([], "/nonexistent/keys_file", str(d2 / "tokens"), boot_fail_closed=False)
    store2.reload()

    assert store2.count() == 0
    assert store2.authenticate("anything") is None
