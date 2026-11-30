"""Credential union store: config keys + keys_file + token dir (stdlib only)."""

import hashlib
import hmac
import logging
import os

log = logging.getLogger("dockerctl")

# token dir file name -> identity source prefix (checked in precedence order)
_TOKEN_FILE_SOURCES = (
    ("token", "dir:token"),
    ("token.grace", "dir:token.grace"),
)

_IDENTITY_SOURCES = ("config", "file", "dir:token", "dir:token.grace")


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
    """Union map of credentials; identity = '<source>:<sha256hex>' per key."""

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

        def add(source, raw):
            key = raw.strip()
            if not key:
                return
            digest = _digest(key)
            if digest not in idents:  # first source wins = highest precedence
                idents[digest] = source + ":" + digest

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
            for name, source in _TOKEN_FILE_SOURCES:
                if name not in present:
                    continue
                path = os.path.join(self._token_dir, name)
                try:
                    with open(path, "r", encoding="utf-8") as fh:
                        for line in fh:
                            add(source, line)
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
