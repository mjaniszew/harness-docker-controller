"""Confirmation gate store (design SS8.6 (c), plan SS2 row 9): host-side
pending-intent record + approval + one-time 10-min token bound to
op+payload, with a JSONL persistence layer (survives object disposal).
Plus the single-writer flock helper shared by the host-side confirm helper
and the watchdog (SS8.7). Stdlib only.
"""

import base64
import fcntl
import hashlib
import hmac
import json
import os
import secrets
import threading
import time

TOKEN_TTL_S = 600.0          # one-time token expiry [DEFAULT] (open-q 3)
INTENT_TTL_S = 600.0         # pending intent expiry (plan row 9 "expires_at")

_DIR_MODE = 0o750


def _payload_hash(op, payload):
    blob = json.dumps(
        {"op": str(op), "payload": payload},
        sort_keys=True, separators=(",", ":"), default=str,
    )
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


class IntentStore:
    """Pending-intent + one-time-token store backed by JSONL files in
    <dir>/ (intents.jsonl, tokens.jsonl). All decisions re-read disk, so
    the state survives object disposal and process restarts."""

    def __init__(self, directory, clock=None, ttl_s=TOKEN_TTL_S,
                 intent_ttl_s=INTENT_TTL_S):
        self.dir = str(directory)
        try:
            os.makedirs(self.dir, mode=_DIR_MODE, exist_ok=True)
        except OSError:
            pass
        self._clock = clock if clock is not None else time.monotonic
        self._ttl_s = float(ttl_s)
        self._intent_ttl_s = float(intent_ttl_s)
        self._lock = threading.Lock()

    # ---- records ----

    def _append(self, name, obj):
        with self._lock:
            with open(os.path.join(self.dir, name), "a", encoding="utf-8") as fh:
                fh.write(json.dumps(obj, separators=(",", ":"), default=str) + "\n")
                fh.flush()
                os.fsync(fh.fileno())

    def _read_all(self, name):
        path = os.path.join(self.dir, name)
        try:
            with open(path, "r", encoding="utf-8") as fh:
                raw = fh.read()
        except OSError:
            return []
        out = []
        for line in raw.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except (TypeError, ValueError):
                continue
            if isinstance(rec, dict):
                out.append(rec)
        return out

    def _last(self, name, pred):
        best = None
        for rec in self._read_all(name):
            if pred(rec):
                best = rec
        return best

    # ---- intent lifecycle ----

    def create_intent(self, op, payload, now=None, intent_ttl_s=None):
        """Step 1 (POST /v1/confirm): record the intent pending + expiry."""
        now = self._clock() if now is None else float(now)
        ttl = float(intent_ttl_s) if intent_ttl_s is not None else self._intent_ttl_s
        rec = {
            "intent_id": "int-" + secrets.token_hex(12),
            "op": str(op),
            "payload_binding": _payload_hash(op, payload),
            "status": "pending_approval",
            "created_at": now,
            "expires_at": now + ttl,
            "approved": False,
        }
        self._append("intents.jsonl", rec)
        return dict(rec)

    def get_intent(self, intent_id):
        base = self._last(
            "intents.jsonl", lambda r: r.get("intent_id") == str(intent_id)
        )
        return dict(base) if base else None

    def approve(self, intent_id, now=None):
        """Host-side approval (dockerctl-confirm approve <id>): marks the
        intent approved; refuses missing/unknown/expired intents."""
        now = self._clock() if now is None else float(now)
        rec = self.get_intent(intent_id)
        if rec is None:
            return False
        if now >= float(rec.get("expires_at", 0.0)):
            return False
        self._append(
            "intents.jsonl",
            {"intent_id": str(intent_id), "approved": True, "approved_at": now},
        )
        return True

    def _intent_effective(self, intent_id, now):
        """Fold the intent record + its approval patches; enforce expiry."""
        updates = [
            r for r in self._read_all("intents.jsonl")
            if r.get("intent_id") == str(intent_id) and (
                "approved" in r and "payload_binding" not in r
                or "payload_binding" in r
            )
        ]
        base = None
        approved_at = None
        for rec in updates:
            if "payload_binding" in rec:
                base = rec
            else:
                approved_at = rec.get("approved_at")
        if base is None:
            return None
        if float(base.get("expires_at", 0.0)) <= float(now):
            merged = dict(base)
            merged["status"] = "expired"
            return merged
        merged = dict(base)
        if approved_at is not None:
            merged["approved"] = True
            merged["status"] = "approved"
        return merged

    # ---- token lifecycle ----

    def issue_token(self, intent_id, now=None, nonce=None, ttl_s=None):
        """Step: ONLY an approved, unexpired intent yields a one-time
        token bound to its op + payload hash; expiry -> None."""
        now = self._clock() if now is None else float(now)
        eff = self._intent_effective(intent_id, now)
        if eff is None or eff.get("status") in ("expired",) or not eff.get("approved"):
            return None
        ttl = float(ttl_s) if ttl_s is not None else self._ttl_s
        token = (nonce() if nonce is not None else secrets.token_urlsafe(32))
        rec = {
            "confirmation_token": _token_key(token),
            "intent_id": str(intent_id),
            "op": eff["op"],
            "payload_binding": eff["payload_binding"],
            "issued_at": now,
            "expires_at": now + ttl,
            "consumed": False,
        }
        self._append("tokens.jsonl", rec)
        return {
            "confirmation_token": token,
            "expires_in_s": int(ttl),
            "intent_id": str(intent_id),
        }

    def consume(self, token, op, payload, now=None):
        """Execution-side check: one-time, expiry, op + payload binding.
        Valid -> the bound intent record; anything else -> None
        (mapped by the API to confirm_expired)."""
        now = self._clock() if now is None else float(now)
        key = _token_key(token)
        rec = self._last(
            "tokens.jsonl", lambda r: r.get("confirmation_token") == key
        )
        if rec is None:
            return None
        if rec.get("consumed"):
            return None
        if now >= float(rec.get("expires_at", 0.0)):
            return None
        if str(rec.get("op")) != str(op) or str(rec.get("payload_binding")) != _payload_hash(op, payload):
            return None
        self._append("tokens.jsonl", {"confirmation_token": key, "consumed": True})
        merged = dict(rec)
        merged["consumed"] = True
        return merged


def _token_key(token):
    """Tokens are hashed on disk (the store is host-side but never plaintext)."""
    return hashlib.sha256(str(token).encode("utf-8")).hexdigest()


def try_lock(lock_path):
    """SS8.7 single-writer: acquire flock exclusive non-blocking; on busy
    return None (caller SKIPS this run; never waits, never overlaps)."""
    parent = os.path.dirname(os.path.abspath(lock_path))
    if parent and not os.path.isdir(parent):
        try:
            os.makedirs(parent, exist_ok=True)
        except OSError:
            return None
    try:
        fh = open(lock_path, "a+")
    except OSError:
        return None
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        try:
            fh.close()
        except OSError:
            pass
        return None
    return fh
