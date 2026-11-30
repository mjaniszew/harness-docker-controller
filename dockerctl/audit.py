"""Audit trail + NDJSON stdout logging (stdlib only)."""

import datetime
import json
import os
import sys


def utc_ts():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


class AuditWriter:
    """JSONL audit file writer + NDJSON stdout event logger."""

    def __init__(self, path):
        self._path = path
        parent = os.path.dirname(os.path.abspath(path))
        if parent:
            os.makedirs(parent, exist_ok=True)

    def request(self, record):
        """Append ONE audit line; flush + fsync; failures propagate (fail-closed)."""
        line = json.dumps(dict(record), separators=(",", ":"), default=str) + "\n"
        with open(self._path, "a", encoding="utf-8") as fh:
            fh.write(line)
            fh.flush()
            os.fsync(fh.fileno())

    def log(self, level, event, **fields):
        """One NDJSON object per line to stdout."""
        rec = {"ts": utc_ts(), "level": level, "event": event, "fields": fields}
        sys.stdout.write(json.dumps(rec, separators=(",", ":"), default=str) + "\n")
        sys.stdout.flush()
