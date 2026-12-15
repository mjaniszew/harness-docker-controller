"""Last-good state file (design SS8.6/8.7): JSONL appends + corrupt-tolerant
reader + an in-flight marker the watchdog skips on. Stdlib only.

File shape (state/last-good.jsonl):
  {"tag": "...", "digest": "sha256:...", "ts": 1600000000.0}
  {"inflight": true, "ts": "..."}          <- in-flight marker line
The last VALID record line is the last-good image; a corrupt trailing line
(partial write) is skipped by the reader, never propagated.
"""

import datetime
import json
import os
import threading


def utc_ts():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def _append(path, obj):
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(obj, separators=(",", ":")) + "\n")
        fh.flush()
        os.fsync(fh.fileno())


def write_last_good(path, tag, digest, ts=None, event=None):
    """Append the {tag, digest, ts[, event]} record BEFORE any cutover (SS8.6)."""
    if ts is None:
        ts = datetime.datetime.now(datetime.timezone.utc).timestamp()
    rec = {"tag": str(tag), "digest": str(digest), "ts": float(ts)}
    if event:
        rec["event"] = str(event)
    _append(path, rec)


def read_last_good(path):
    """Return the LAST VALID record, skipping malformed trailing lines
    (partial-write tolerance, row 2); None for an unreadable/absent file."""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            lines = fh.read().splitlines()
    except OSError:
        return None
    best = None
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except (TypeError, ValueError):
            continue
        if not isinstance(rec, dict):
            continue
        if rec.get("tag") and "digest" in rec:
            best = rec
    return best


def set_inflight(path):
    _append(path, {"inflight": True, "ts": utc_ts()})


def clear_inflight(path):
    _append(path, {"inflight": False, "ts": utc_ts()})


def read_inflight(path):
    """True while the LAST in-flight marker on file is 'true' (watchdog
    skip flag, SS8.7); unreadable/absent -> False (never blocks watchdog)."""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            lines = fh.read().splitlines()
    except OSError:
        return False
    marker = False
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except (TypeError, ValueError):
            continue
        if isinstance(rec, dict) and "inflight" in rec:
            marker = bool(rec.get("inflight"))
    return marker
