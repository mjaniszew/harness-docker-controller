"""P3 RED tests - last-good state file (matrix rows 1-2, design SS8.6/8.7).

Row 1 statefile_writer_append: the JSONL record {tag, digest, ts} is appended
BEFORE any cutover; the last line reads back as the last-good record.
Row 2 statefile_digest_fallback: the reader tolerates corruption - malformed
trailing lines are skipped; the digest remains usable (no exception escapes).
"""

import json
import os
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from dockerctl.statefile import read_last_good, write_last_good  # noqa: E402


def _rec(tag, digest, ts):
    return {"tag": tag, "digest": digest, "ts": ts}


def test_statefile_writer_append(tmp_path):
    path = tmp_path / "last-good.jsonl"
    write_last_good(str(path), "bob-the-agent:1.0.3", "sha256:%s" % ("a" * 64), 1600000000.0)
    write_last_good(str(path), "bob-the-agent:1.0.4", "sha256:%s" % ("b" * 64), 1600000100.0)
    lines = path.read_text().splitlines()
    assert len(lines) == 2
    last = json.loads(lines[-1])
    assert last["tag"] == "bob-the-agent:1.0.4"
    assert last["digest"] == "sha256:%s" % ("b" * 64)
    assert float(last["ts"]) == 1600000100.0
    read = read_last_good(str(path))
    assert read["tag"] == "bob-the-agent:1.0.4"
    assert read["digest"] == "sha256:%s" % ("b" * 64)


def test_statefile_digest_fallback(tmp_path):
    path = tmp_path / "last-good.jsonl"
    write_last_good(str(path), "bob-the-agent:1.0.3", "sha256:%s" % ("a" * 64), 1600000000.0)
    # corrupt the LAST record (partial write) with garbage on a trailing line
    with open(str(path), "a") as fh:
        fh.write("{corrupt-trailing-record-no json!!\n")
        fh.write("   \n")  # whitespace-only line tolerated
    read = read_last_good(str(path))
    # reader SKIPS malformed lines; the last VALID record's digest stays usable
    assert read is not None
    assert read["tag"] == "bob-the-agent:1.0.3"
    assert read["digest"] == "sha256:%s" % ("a" * 64)
    # an all-garbage file degrades to None instead of raising
    bad = tmp_path / "bad.jsonl"
    bad.write_text("garbage\nmore garbage\n")
    assert read_last_good(str(bad)) is None
    # a missing file is also None, never an exception
    assert read_last_good(str(tmp_path / "absent.jsonl")) is None


def test_statefile_inflight_marker(tmp_path):
    """Watchdog skip flag: the state file carries an update-in-flight marker
    (design SS8.7 single-writer state; matrix row 24 consumer)."""
    import importlib
    statefile = importlib.import_module("dockerctl.statefile")
    path = tmp_path / "last-good.jsonl"
    assert statefile.read_inflight(str(path)) is False
    statefile.set_inflight(str(path))
    assert statefile.read_inflight(str(path)) is True
    read_last_good(str(path), tag="bob-the-agent:1.0.4", digest="sha256:%s" % ("b" * 64), ts=1.0)
    assert statefile.read_last_good(str(path))["tag"] == "bob-the-agent:1.0.4"
    assert statefile.read_inflight(str(path)) is True  # marker survives record appends
    statefile.clear_inflight(str(path))
    assert statefile.read_inflight(str(path)) is False
