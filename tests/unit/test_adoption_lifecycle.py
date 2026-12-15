# P2R2 WP1 RED-first tests (review NEW-ISSUE #1, MAJOR): adoption slot
# lifecycle.
#
# Defect pinned RED: dockerctl/jobs.py AdoptionSlots.release() has ZERO
# production call sites. Reconciler runs boot-only; adopted RUNNING rows are
# registered RUNNING forever and their slot is never released: after one
# restart with N live adoptees the effective cap is (cap - N) forever, and
# N >= concurrent_execs bricks all new starts with 429 until daemon restart.
#
# Binding contracts pinned here (WP2 implements in dockerctl.jobs):
#   - Reconciler.start_watcher(interval_s, stop_event=None) (name exact):
#     ONE daemon thread looping sleep(interval_s), then a bounded
#     per-adoptee pass: for each registry row with reconciled=True and
#     state RUNNING, docker-inspect that container through the runner; on
#     inspect rc != 0 (container gone) or Status != "running": transition
#     the row ONCE (state=exited + exit_code from the inspect payload when
#     available, else state=lost) and call adoption_slots.release()
#     EXACTLY ONCE for that job_id. A row never RUNNING (registered-lost
#     adoptee) takes and releases nothing; already-terminal rows are
#     skipped (idempotent: no double release on a concurrent flip).
#   - Reconciler.stop_watcher() joins the thread cleanly (bounded join).
#   - The watcher does inspect-only + registry updates + slot release:
#     NO ["rm", ...] reaping (reaping stays boot-only, M5 semantics).
#
# Test 1 arithmetic note (spec-literal): the end state pins "BOTH rows off
# running (exited/lost)" and "total decremented by 2", so TWO RUNNING
# adoptees are staged — one per watcher branch (inspect-exited and
# inspect-gone); the spec's slots.count==1 checkpoint is asserted after the
# first reconcile exactly as written.
#
# Runner stubs return 3-tuples (rc, stdout, stderr) per the binding; the
# _ps_entry/_make_runner style mirrors tests/unit/test_reconcile_p2fix.py
# (copied, NOT imported). Repo convention: dockerctl imports INSIDE test
# functions (RED-first).

import json
import time



def _ndjson(rows):
    """Task 06 (RV-13): real `docker ps --format {{json .}}` is NDJSON (one
    object per line), never one JSON list - the old fixture masked the bug."""
    if isinstance(rows, list):
        return "".join(json.dumps(r) + "\n" for r in rows)
    return json.dumps(rows)

def _ps_entry(cid, name, job_label=None, state="running"):
    labels = ["dockerctl.owner=dockerctl"]
    if job_label is not None:
        labels.insert(0, "dockerctl.job_id=%s" % job_label)
    return {"ID": cid, "Names": "/" + name, "State": state, "Labels": ",".join(labels)}


def _make_runner(state):
    # 3-tuple stub keyed on argv[:1]: "ps" -> docker-ps JSON list; "inspect"
    # -> container inspect payload keyed by ps-visible ID or name; any other
    # subcommand is recorded-but-rejected (the watcher must never call it,
    # so the no-rm contract is pinned by observation).
    def runner(argv):
        state["recorded"].append(list(argv))
        if argv[:1] == ["ps"]:
            return (0, _ndjson(state["ps"]), "")
        if argv[:1] == ["inspect"]:
            target = argv[-1].lstrip("/")
            data = state["inspects"].get(argv[-1]) or state["inspects"].get(target)
            if data is None:
                return (1, "", "no such object: %s" % argv[-1])
            return (0, json.dumps([data]), "")
        return (1, "", "unsupported argv: %r" % (argv,))

    return runner


def _wait_until(predicate, timeout_s=3.0):
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


class _CountingSlots:
    """AdoptionSlots-shaped wrapper counting release() calls (exact-once pin)."""

    def __init__(self):
        from dockerctl.jobs import AdoptionSlots

        self._slots = AdoptionSlots()
        self.release_calls = 0

    @property
    def count(self):
        return self._slots.count

    def take(self):
        self._slots.take()

    def release(self):
        self.release_calls += 1
        self._slots.release()


def test_watcher_releases_slot_and_flips_row_when_adoptee_terminal():
    # NEW-ISSUE #1 (lifecycle): first boot pass adopts ONE RUNNING container
    # (spec checkpoint slots.count == 1); a second boot-style pass registers
    # a SECOND RUNNING adoptee. The stub is then changed so inspect reports
    # the first adoptee Status "exited" (ExitCode 3) and the container GONE
    # (inspect rc=1) for the second. start_watcher(0.05): within ~2 s BOTH
    # rows are off "running" (exited / lost), slots.count == 0, release()
    # was called EXACTLY once per row (total decremented by 2), and NO
    # ["rm", ...] was recorded in the runner.
    from dockerctl.jobs import JobRegistry, Reconciler

    state = {
        "recorded": [],
        "ps": [_ps_entry("c1", "dockerctl-run-aaaa1111", job_label="jid-1")],
        "inspects": {},
    }
    running1 = {"Id": "c1", "State": {"Status": "running", "ExitCode": 0}}
    running2 = {"Id": "c2", "State": {"Status": "running", "ExitCode": 0}}
    for key in ("c1", "dockerctl-run-aaaa1111"):
        state["inspects"][key] = running1

    slots = _CountingSlots()
    registry = JobRegistry()
    reconciler = Reconciler(_make_runner(state), registry, adoption_slots=slots)

    assert reconciler.reconcile() == (1, 0, 0)
    assert registry.get("jid-1")["state"] == "running"
    assert slots.count == 1
    assert slots.release_calls == 0

    state["ps"] = [_ps_entry("c2", "dockerctl-run-bbbb2222", job_label="jid-2")]
    for key in ("c2", "dockerctl-run-bbbb2222"):
        state["inspects"][key] = running2
    assert reconciler.reconcile() == (1, 0, 0)
    assert registry.get("jid-2")["state"] == "running"
    assert slots.count == 2

    exited = {"Id": "c1", "State": {"Status": "exited", "ExitCode": 3}}
    for key in ("c1", "dockerctl-run-aaaa1111"):
        state["inspects"][key] = exited
    for key in ("c2", "dockerctl-run-bbbb2222"):
        del state["inspects"][key]
    state["ps"] = []

    reconciler.start_watcher(0.05)
    try:
        assert _wait_until(
            lambda: (registry.get("jid-1") or {}).get("state") == "exited"
            and (registry.get("jid-2") or {}).get("state") == "lost",
            timeout_s=2.0,
        ), (registry.get("jid-1"), registry.get("jid-2"))
        time.sleep(0.15)  # let a few more watcher passes run
        assert registry.get("jid-1")["state"] == "exited"
        assert registry.get("jid-1")["exit_code"] == 3
        assert registry.get("jid-2")["state"] == "lost"
        assert slots.count == 0
        assert slots.release_calls == 2, slots.release_calls
        assert all(argv[:1] != ["rm"] for argv in state["recorded"]), state["recorded"]
    finally:
        reconciler.stop_watcher()


def test_watcher_ignores_still_running_adoptees():
    # NEW-ISSUE #1 (lifecycle): an adoptee still "running" across several
    # watcher passes keeps its registry row RUNNING, keeps holding its
    # slot, releases nothing, and the watcher cycles do not error (the
    # final stop_watcher() joins cleanly).
    from dockerctl.jobs import JobRegistry, Reconciler

    state = {
        "recorded": [],
        "ps": [_ps_entry("c9", "dockerctl-run-cccc3333", job_label="jid-9")],
        "inspects": {},
    }
    running = {"Id": "c9", "State": {"Status": "running", "ExitCode": 0}}
    for key in ("c9", "dockerctl-run-cccc3333"):
        state["inspects"][key] = running

    slots = _CountingSlots()
    registry = JobRegistry()
    reconciler = Reconciler(_make_runner(state), registry, adoption_slots=slots)
    assert reconciler.reconcile() == (1, 0, 0)
    assert slots.count == 1

    reconciler.start_watcher(0.05)
    try:
        time.sleep(0.35)  # ~7 watcher passes over a still-running adoptee
        assert registry.get("jid-9")["state"] == "running"
        assert slots.count == 1
        assert slots.release_calls == 0
    finally:
        reconciler.stop_watcher()


def test_watcher_is_idempotent_per_row():
    # NEW-ISSUE #1 (lifecycle): after a row flipped terminal and its slot
    # was released, later watcher passes do NOT release again: the release
    # total stays == the number of rows that flipped (1), slots.count stays
    # at its floor 0 across further passes, and the row stays exited.
    from dockerctl.jobs import JobRegistry, Reconciler

    state = {
        "recorded": [],
        "ps": [_ps_entry("c7", "dockerctl-run-dddd4444", job_label="jid-7")],
        "inspects": {},
    }
    running = {"Id": "c7", "State": {"Status": "running", "ExitCode": 0}}
    for key in ("c7", "dockerctl-run-dddd4444"):
        state["inspects"][key] = running

    slots = _CountingSlots()
    registry = JobRegistry()
    reconciler = Reconciler(_make_runner(state), registry, adoption_slots=slots)
    assert reconciler.reconcile() == (1, 0, 0)
    assert slots.count == 1

    for key in ("c7", "dockerctl-run-dddd4444"):
        state["inspects"][key] = {"Id": "c7", "State": {"Status": "exited", "ExitCode": 2}}

    reconciler.start_watcher(0.05)
    try:
        assert _wait_until(
            lambda: (registry.get("jid-7") or {}).get("state") == "exited"
            and slots.release_calls >= 1,
            timeout_s=2.0,
        ), (registry.get("jid-7"), slots.release_calls)
        time.sleep(0.3)  # several further watcher passes must not re-release
        assert registry.get("jid-7")["state"] == "exited"
        assert slots.release_calls == 1, slots.release_calls
        assert slots.count == 0
    finally:
        reconciler.stop_watcher()


def test_stop_watcher_joins_thread():
    # NEW-ISSUE #1 (lifecycle): stop_watcher() returns promptly (< 2 s —
    # bounded join of the daemon thread) and the observable adoption state
    # is stable afterwards (the still-running adoptee keeps its row and its
    # held slot; no stray assertions beyond the join semantics).
    from dockerctl.jobs import JobRegistry, Reconciler

    state = {
        "recorded": [],
        "ps": [_ps_entry("c4", "dockerctl-run-eeee5555", job_label="jid-4")],
        "inspects": {},
    }
    running = {"Id": "c4", "State": {"Status": "running", "ExitCode": 0}}
    for key in ("c4", "dockerctl-run-eeee5555"):
        state["inspects"][key] = running

    slots = _CountingSlots()
    registry = JobRegistry()
    reconciler = Reconciler(_make_runner(state), registry, adoption_slots=slots)
    assert reconciler.reconcile() == (1, 0, 0)
    assert slots.count == 1

    reconciler.start_watcher(0.05)
    time.sleep(0.12)
    started = time.monotonic()
    reconciler.stop_watcher()
    elapsed = time.monotonic() - started
    assert elapsed < 2.0, elapsed
    assert registry.get("jid-4")["state"] == "running"
    assert slots.count == 1
