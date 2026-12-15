"""Confirmation gate store (design SS8.6 (c), plan SS2 row 9): host-side
pending-intent record + approval + one-time 10-min token bound to
op+payload, with a JSONL persistence layer (survives object disposal).
Plus the single-writer flock helper shared by the host-side confirm helper
and the watchdog (SS8.7). Stdlib only.
"""

import base64
import contextlib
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
    the state survives object disposal and process restarts.

    Task 01 (RV-17): every read-check-append runs under a thread RLock AND
    an exclusive fcntl.flock on <dir>/.store.lock, because the daemon and
    the host-side dockerctl-confirm helper are separate processes sharing
    these files. Times are WALL-CLOCK (time.time) so persisted expiries
    survive a reboot; rows written by the old monotonic clock carry tiny
    expires_at values and are therefore always expired.
    """

    def __init__(self, directory, clock=None, ttl_s=TOKEN_TTL_S,
                 intent_ttl_s=INTENT_TTL_S):
        self.dir = str(directory)
        try:
            os.makedirs(self.dir, mode=_DIR_MODE, exist_ok=True)
        except OSError:
            pass
        self._clock = clock if clock is not None else time.time
        self._ttl_s = float(ttl_s)
        self._intent_ttl_s = float(intent_ttl_s)
        self._lock = threading.RLock()
        self._depth = 0

    # ---- locking ----

    @contextlib.contextmanager
    def _locked(self):
        """Thread + cross-process exclusive section (re-entrant per thread;
        the flock is taken only at the outermost level)."""
        with self._lock:
            self._depth += 1
            fh = None
            try:
                if self._depth == 1:
                    fh = open(os.path.join(self.dir, ".store.lock"), "a+")
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
                yield
            finally:
                self._depth -= 1
                if fh is not None:
                    try:
                        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                    finally:
                        fh.close()

    # ---- records ----

    def _append(self, name, obj):
        """Unlocked inner write: callers hold _locked()."""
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

    def _now(self, now):
        return self._clock() if now is None else float(now)

    # ---- intent lifecycle ----

    def create_intent(self, op, payload, now=None, intent_ttl_s=None, owner=None):
        """Record the intent pending + expiry, bound to the creating
        identity (owner) and carrying the payload for host-side review."""
        now = self._now(now)
        ttl = float(intent_ttl_s) if intent_ttl_s is not None else self._intent_ttl_s
        rec = {
            "intent_id": "int-" + secrets.token_hex(12),
            "op": str(op),
            "payload": payload,
            "payload_binding": _payload_hash(op, payload),
            "owner": owner,
            "status": "pending_approval",
            "created_at": now,
            "expires_at": now + ttl,
            "approved": False,
        }
        with self._locked():
            self._append("intents.jsonl", rec)
        return dict(rec)

    def _fold(self, rows, now):
        """Fold one intent's base record + patches into its effective view."""
        base = None
        patch = {}
        for rec in rows:
            if "payload_binding" in rec:
                base = rec
            else:
                for key in ("approved_at", "rejected_at", "issued_at"):
                    if key in rec:
                        patch[key] = rec[key]
        if base is None:
            return None
        merged = dict(base)
        merged.update(patch)
        merged["approved"] = "approved_at" in patch
        merged["rejected"] = "rejected_at" in patch
        merged["issued"] = "issued_at" in patch
        if merged["rejected"]:
            merged["status"] = "rejected"
        elif float(base.get("expires_at", 0.0)) <= float(now):
            merged["status"] = "expired"
        elif merged["issued"]:
            merged["status"] = "issued"
        elif merged["approved"]:
            merged["status"] = "approved"
        else:
            merged["status"] = "pending_approval"
        return merged

    def _intent_effective(self, intent_id, now):
        rows = [r for r in self._read_all("intents.jsonl")
                if r.get("intent_id") == str(intent_id)]
        return self._fold(rows, now)

    def get_intent(self, intent_id, now=None):
        return self._intent_effective(intent_id, self._now(now))

    def list_intents(self, now=None):
        """Effective view of every intent (oldest first)."""
        now = self._now(now)
        grouped = {}
        for rec in self._read_all("intents.jsonl"):
            iid = rec.get("intent_id")
            if iid:
                grouped.setdefault(str(iid), []).append(rec)
        out = [self._fold(rows, now) for rows in grouped.values()]
        return [r for r in out if r is not None]

    def approve(self, intent_id, now=None):
        """Host-side approval (dockerctl-confirm approve <id>) ONLY: marks a
        pending, unexpired intent approved; anything else -> False."""
        now = self._now(now)
        with self._locked():
            eff = self._intent_effective(intent_id, now)
            if eff is None or eff["status"] != "pending_approval":
                return False
            self._append("intents.jsonl",
                         {"intent_id": str(intent_id), "approved_at": now})
            return True

    def reject(self, intent_id, now=None):
        """Host-side rejection: a pending/approved (not yet issued, not
        expired) intent can never yield a token afterwards."""
        now = self._now(now)
        with self._locked():
            eff = self._intent_effective(intent_id, now)
            if eff is None or eff["status"] not in ("pending_approval", "approved"):
                return False
            self._append("intents.jsonl",
                         {"intent_id": str(intent_id), "rejected_at": now})
            return True

    # ---- token lifecycle ----

    def issue_token(self, intent_id, now=None, nonce=None, ttl_s=None, identity=None):
        """ONLY an approved, unexpired, never-issued intent yields a
        one-time token bound to its op + payload hash (+ owner). When an
        identity is given it must equal the intent owner."""
        now = self._now(now)
        with self._locked():
            eff = self._intent_effective(intent_id, now)
            if eff is None or eff["status"] != "approved":
                return None
            owner = eff.get("owner")
            if identity is not None and owner is not None and owner != identity:
                return None
            ttl = float(ttl_s) if ttl_s is not None else self._ttl_s
            token = (nonce() if nonce is not None else secrets.token_urlsafe(32))
            self._append("intents.jsonl",
                         {"intent_id": str(intent_id), "issued_at": now})
            self._append("tokens.jsonl", {
                "confirmation_token": _token_key(token),
                "intent_id": str(intent_id),
                "op": eff["op"],
                "payload_binding": eff["payload_binding"],
                "owner": owner,
                "issued_at": now,
                "expires_at": now + ttl,
                "consumed": False,
            })
        return {
            "confirmation_token": token,
            "expires_in_s": int(ttl),
            "intent_id": str(intent_id),
        }

    def consume(self, token, op, payload, now=None, identity=None):
        """Execution-side check: one-time (atomic), expiry, op + payload
        binding, owner. Valid -> the bound token record; else None."""
        now = self._now(now)
        key = _token_key(token)
        with self._locked():
            rows = [r for r in self._read_all("tokens.jsonl")
                    if r.get("confirmation_token") == key]
            base = None
            consumed = False
            for rec in rows:
                if "op" in rec:
                    base = rec
                elif rec.get("consumed"):
                    consumed = True
            if base is None or consumed:
                return None
            if now >= float(base.get("expires_at", 0.0)):
                return None
            if str(base.get("op")) != str(op) or \
                    str(base.get("payload_binding")) != _payload_hash(op, payload):
                return None
            owner = base.get("owner")
            if identity is not None and owner is not None and owner != identity:
                return None
            self._append("tokens.jsonl", {"confirmation_token": key, "consumed": True})
        merged = dict(base)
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
