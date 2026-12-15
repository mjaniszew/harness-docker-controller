"""Credential union store: config keys + keys_file + token dir (stdlib only)."""

import hashlib
import hmac
import logging
import os

log = logging.getLogger("dockerctl")

# token dir file names (checked in precedence order). Task 01 (RV-24): both
# files belong to ONE rotating agent credential, so every key found there
# maps to the single stable identity DIR_IDENTITY - rotating token ->
# token.grace + new token keeps job ownership and confirm intents intact.
_TOKEN_FILE_NAMES = ("token", "token.grace")
DIR_IDENTITY = "dir:tokens"

_IDENTITY_SOURCES = ("config", "file", "dir")


class CredentialError(Exception):
    pass


def _digest(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def identity_source(identity):
    """Derive the source prefix from an identity string, or None."""
    if identity is None:
        return None
    for source in _IDENTITY_SOURCES:
        if identity.startswith(source + ":"):
            return source
    return None


class CredentialStore:
    """Union map of credentials. identity = '<source>:<sha256hex>' per
    config/keys_file key; every token-dir key maps to DIR_IDENTITY."""

    def __init__(self, config_keys, keys_file, token_dir, boot_fail_closed=True):
        self._config_keys = list(config_keys or [])
        self._keys_file = keys_file
        self._token_dir = token_dir
        self._boot_fail_closed = bool(boot_fail_closed)
        self._idents = {}
        self.reload()
        if self.count() == 0:
            if self._boot_fail_closed:
                raise CredentialError("zero credentials available from all sources")
            log.error(
                "zero credentials available (config keys, keys_file, token dir); "
                "booting fail-open only because boot_fail_closed=false"
            )

    def reload(self):
        """Rebuild the union map; erroring sources contribute nothing."""
        idents = {}

        def add(source, raw, identity=None):
            key = raw.strip()
            if not key:
                return
            digest = _digest(key)
            if digest not in idents:  # first source wins = highest precedence
                idents[digest] = identity or (source + ":" + digest)

        for key in self._config_keys:
            add("config", key)

        if self._keys_file:
            try:
                with open(self._keys_file, "r", encoding="utf-8") as fh:
                    for line in fh:
                        add("file", line)
            except OSError as exc:
                log.warning("keys_file unreadable; source contributes nothing: %s", exc)

        if self._token_dir:
            try:
                present = set(os.listdir(self._token_dir))
            except OSError as exc:
                log.warning("token_dir unreadable; source contributes nothing: %s", exc)
                present = set()
            for name in _TOKEN_FILE_NAMES:
                if name not in present:
                    continue
                path = os.path.join(self._token_dir, name)
                try:
                    with open(path, "r", encoding="utf-8") as fh:
                        for line in fh:
                            add("dir", line, identity=DIR_IDENTITY)
                except OSError as exc:
                    log.warning("token file %s unreadable; contributes nothing: %s", name, exc)

        self._idents = idents

    def authenticate(self, bearer):
        if bearer is None:
            return None
        key = str(bearer).strip()
        if not key:
            return None
        digest = _digest(key)
        for stored, identity in self._idents.items():
            if hmac.compare_digest(digest, stored):
                return identity
        return None

    def count(self):
        return len(self._idents)
