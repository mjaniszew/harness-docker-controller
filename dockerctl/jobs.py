"""Job machinery: ring buffers, supervisor, registry, reconcile + the
adoption-slot watcher (stdlib only)."""

import datetime
import json
import os
import signal
import subprocess
import threading
import time

RUNNING = "running"
EXITED = "exited"
CANCELLED = "cancelled"
REAPED = "reaped"
LOST = "lost"
FAILED = "failed"  # task 02: a run whose container could not be started

TERMINAL_STATES = frozenset({EXITED, CANCELLED, REAPED, LOST, FAILED})

_JOB_PREFIX = "dockerctl-job-"
_RUN_PREFIX = "dockerctl-run-"
_OWNER_LABEL = "dockerctl.owner"


def _utc_ts():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


class BufferLost(Exception):
    """Raised when a requested stream offset was already evicted."""

    def __init__(self, message="", frontier=0):
        super().__init__(message)
        self.frontier = int(frontier)


class RingBuffer:
    """Per-stream bounded byte buffer; replays the surviving suffix."""

    def __init__(self, cap_bytes):
        cap = int(cap_bytes)
        if cap < 0:
            raise ValueError("cap_bytes must be >= 0")
        self._cap = cap
        self._lock = threading.Lock()
        self._chunks = []  # list of [start_offset, bytes]
        self._size = 0
        self._written = 0  # cumulative bytes written (next offset)
        self._dropped = 0  # eviction frontier: first buffered offset
        self.ever_lost = False

    @property
    def cap_bytes(self):
        return self._cap

    @property
    def frontier(self):
        with self._lock:
            return self._dropped

    @property
    def written(self):
        with self._lock:
            return self._written

    @property
    def lost(self):
        with self._lock:
            return self.ever_lost

    def write(self, data):
        """Append bytes; returns (offset_of_first_byte, evicted_flag)."""
        data = bytes(data)
        with self._lock:
            offset = self._written
            dropped = 0
            if data:
                self._written += len(data)
                self._chunks.append([offset, data])
                self._size += len(data)
                if self._cap > 0:
                    while self._size > self._cap and self._chunks:
                        overflow = self._size - self._cap
                        first = self._chunks[0]
                        if overflow >= len(first[1]):
                            self._chunks.pop(0)
                            self._size -= len(first[1])
                            dropped += len(first[1])
                        else:
                            first[1] = first[1][overflow:]
                            first[0] += overflow
                            self._size -= overflow
                            dropped += overflow
                else:
                    dropped = self._size
                    self._chunks = []
                    self._size = 0
                self._dropped += dropped
                if dropped:
                    self.ever_lost = True
            else:
                self._written += 0
            return (offset, dropped > 0)

    def read_from(self, offset):
        """Return the buffered chunks covering [offset, end).

        Chunk boundaries preserved; raises BufferLost when <offset> is below
        the eviction frontier.
        """
        with self._lock:
            if offset < self._dropped:
                raise BufferLost(
                    "stream offset %d below eviction frontier %d" % (offset, self._dropped),
                    frontier=self._dropped,
                )
            out = []
            for start, data in self._chunks:
                begin = start if start >= offset else offset
                end = start + len(data)
                if begin < end:
                    out.append(data[begin - start:])
            return out


class AdoptionSlots:
    """Shared counter of anonymous slots held by adopted RUNNING containers.

    Adoptees carry no client identity, so they occupy slots in this separate
    thread-safe counter; the Api subtracts it from the global budget before
    per-identity concurrency admission.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._count = 0

    @property
    def count(self):
        with self._lock:
            return self._count

    def take(self):
        with self._lock:
            self._count += 1

    def release(self):
        with self._lock:
            if self._count > 0:
                self._count -= 1


class JobRegistry:
    """Thread-safe job_id -> record map."""

    def __init__(self):
        self._lock = threading.Lock()
        self._records = {}

    def register(self, record):
        with self._lock:
            job_id = str(record.get("job_id"))
            self._records[job_id] = dict(record)

    def update(self, job_id, **fields):
        with self._lock:
            rec = self._records.get(str(job_id))
            if rec is None:
                return None
            # terminal_at stamping (item 8.2): every update that flips a
            # record into a terminal state also records WHEN it flipped
            # (never overwritten once set; never pruned without it).
            if fields.get("state") in TERMINAL_STATES:
                if "terminal_at" not in fields and not rec.get("terminal_at"):
                    fields["terminal_at"] = _utc_ts()
            rec.update(fields)
            return dict(rec)

    def get(self, job_id):
        with self._lock:
            rec = self._records.get(str(job_id))
            return dict(rec) if rec is not None else None

    def active_for(self, identity):
        with self._lock:
            return [
                dict(rec)
                for rec in self._records.values()
                if rec.get("identity") == identity
                and rec.get("state") not in TERMINAL_STATES
            ]

    def all_records(self):
        with self._lock:
            return [dict(rec) for rec in self._records.values()]

    def prune_terminal(self, older_than_s):
        """Remove terminal records whose terminal_at is older than the window.

        Conservative: records WITHOUT a recorded terminal_at (reconciled /
        foreign rows) are NEVER pruned. Returns the removed-record count.
        """
        cutoff = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(
            seconds=float(older_than_s)
        )
        removed = 0
        with self._lock:
            for job_id in list(self._records):
                rec = self._records[job_id]
                if rec.get("state") not in TERMINAL_STATES:
                    continue
                raw = rec.get("terminal_at")
                if not raw:
                    continue
                try:
                    flipped = datetime.datetime.fromisoformat(str(raw))
                except ValueError:
                    continue
                if flipped.tzinfo is None:
                    flipped = flipped.replace(tzinfo=datetime.timezone.utc)
                if flipped < cutoff:
                    del self._records[job_id]
                    removed += 1
        return removed


class JobHandle:
    """Live view over a supervised child process."""

    __slots__ = ("popen", "state", "exit_code", "duration_ms", "ring_out", "ring_err", "_terminal")

    def __init__(self, popen, ring_out, ring_err):
        self.popen = popen
        self.state = RUNNING
        self.exit_code = None
        self.duration_ms = None
        self.ring_out = ring_out
        self.ring_err = ring_err
        self._terminal = threading.Event()

    def wait_terminal(self, timeout):
        return self._terminal.wait(timeout)

    def signal_terminal(self):
        self._terminal.set()

    @property
    def bytes_out(self):
        return self.ring_out.written

    @property
    def bytes_err(self):
        return self.ring_err.written

    @property
    def buffers_lost(self):
        return bool(self.ring_out.lost or self.ring_err.lost)


def _pump(stream, ring):
    try:
        while True:
            chunk = stream.read(4096)
            if not chunk:
                break
            ring.write(chunk)
    except (OSError, ValueError):
        pass
    finally:
        try:
            stream.close()
        except Exception:
            pass


def _write_stdin(proc, payload):
    """Feeds one stdin payload into the child, then closes the pipe."""
    stream = proc.stdin
    if stream is None:
        return
    try:
        stream.write(payload)
        stream.flush()
    except (OSError, ValueError):
        pass
    finally:
        try:
            stream.close()
        except Exception:
            pass


def _kill_tree(proc):
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except (OSError, ProcessLookupError):
        try:
            proc.kill()
        except OSError:
            pass


class JobSupervisor:
    """Supervises one child process with two ring-buffered output streams."""

    def __init__(self, argv, timeout_s, ring_out, ring_err, on_exit=None, job_id=None,
                 stdin_payload=None):
        self.argv = list(argv)
        self.timeout_s = float(timeout_s)
        self.ring_out = ring_out
        self.ring_err = ring_err
        self.job_id = job_id
        self._on_exit = on_exit
        self._stdin_payload = stdin_payload
        self._proc = None
        self._handle = None
        self._t0 = None

    def start(self):
        """Spawn the child; returns immediately with a live handle."""
        self._t0 = time.monotonic()
        proc = subprocess.Popen(
            self.argv,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            stdin=subprocess.PIPE if self._stdin_payload is not None else None,
            start_new_session=True,
        )
        self._proc = proc
        self._handle = JobHandle(proc, self.ring_out, self.ring_err)
        if self._stdin_payload is not None:
            threading.Thread(
                target=_write_stdin, args=(proc, self._stdin_payload), daemon=True
            ).start()
        threading.Thread(
            target=_pump, args=(proc.stdout, self.ring_out), daemon=True
        ).start()
        threading.Thread(
            target=_pump, args=(proc.stderr, self.ring_err), daemon=True
        ).start()
        threading.Thread(target=self._supervise, daemon=True).start()
        return self._handle

    @property
    def popen(self):
        return self._proc

    @property
    def handle(self):
        return self._handle

    def cancel(self):
        """Kill the child tree; the supervise thread completes normally."""
        proc = self._proc
        if proc is not None and proc.poll() is None:
            _kill_tree(proc)

    def _supervise(self):
        proc = self._proc
        handle = self._handle
        code = None
        try:
            code = proc.wait(timeout=self.timeout_s)
        except subprocess.TimeoutExpired:
            _kill_tree(proc)
            try:
                proc.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                pass
            code = 124
            try:
                proc.returncode = 124
            except Exception:
                pass
        if code is None:
            code = proc.returncode if proc.returncode is not None else -1
        handle.exit_code = int(code)
        handle.state = EXITED
        handle.duration_ms = int((time.monotonic() - self._t0) * 1000)
        handle.signal_terminal()
        if self._on_exit is not None:
            try:
                self._on_exit(self.job_id, handle.exit_code, handle.duration_ms, handle)
            except Exception:
                pass


class Reconciler:
    """Boots from docker ps: adopt labeled job containers, reap leftovers.

    Reap requires BOTH an owned name prefix (dockerctl-run- / dockerctl-job-)
    AND the owner label (ps-filtered) before rm -f; labeled containers with
    foreign names (label squats) are left alone and counted as skipped.
    Adoption keys on the dockerctl.job_id label + an owned name prefix; a
    RUNNING adoptee takes one anonymous AdoptionSlots slot.

    reconcile() returns (adopted, reaped, skipped).

    Adoption-slot lifecycle (P2R2, review NEW-ISSUE #1): boot reconcile
    alone left adopted RUNNING rows registered RUNNING FOREVER — their slot
    was never released (release() had zero production call sites), so after
    one restart with N >= concurrent_execs live adoptees every new start
    was bricked with 429 until daemon restart. start_watcher() runs ONE
    daemon thread (production observability loop) that periodically inspects
    each adopted (reconciled=True, state=running) registry row through the
    runner and, when the container is gone (inspect rc != 0) or no longer
    running, transitions the row (exited + exit code from the inspect
    payload when available, else lost) and calls adoption_slots.release()
    EXACTLY ONCE for that job_id (critical-section state re-check makes the
    transition idempotent under concurrent passes / flips by others). The
    watcher NEVER reaps: inspect + registry updates + slot release only (no
    ps, no rm — reaping stays boot-only, M5 semantics preserved).
    stop_watcher() joins the thread cleanly (bounded join, daemon thread);
    it is a safe no-op when the watcher was never started.
    """

    # task 06 (RV-13): -a (exited/created orphans too) + --no-trunc; the
    # output is NDJSON (one JSON object per line), parsed line by line
    PS_ARGV = [
        "ps",
        "-a",
        "--no-trunc",
        "--filter",
        "label=%s=dockerctl" % _OWNER_LABEL,
        "--format",
        "{{json .}}",
    ]

    def __init__(self, runner, registry, adoption_slots=None):
        self._runner = runner
        self._registry = registry
        self._adoption_slots = adoption_slots
        # adoption-slot watcher state (P2R2 FIX 1)
        self._watch_thread = None
        self._watch_stop = None
        self._watch_interval = 5.0
        self._release_terminal = True
        self._watched_lock = threading.Lock()

    @staticmethod
    def _norm(res):
        if len(res) == 2:
            return (res[0], res[1], "")
        return (res[0], res[1], res[2])

    def _parse_labels(self, raw):
        labels = {}
        for part in str(raw or "").split(","):
            if not part:
                continue
            key, _, value = part.partition("=")
            if key:
                labels[key] = value
        return labels

    def _container_name(self, row):
        names = row.get("Names")
        if isinstance(names, (list, tuple)):
            names = names[0] if names else ""
        return str(names or "").lstrip("/")

    def _inspect(self, target):
        if self._runner is None:
            raise RuntimeError("no runner for inspect")
        res = self._runner(["inspect", target])
        rc, stdout, stderr = self._norm(tuple(res))
        if rc != 0:
            return None
        try:
            payload = json.loads(stdout)
            return payload[0] if isinstance(payload, list) and payload else None
        except (TypeError, ValueError, KeyError, IndexError):
            return None

    def _adopt(self, job_id, name, cid, payload):
        status = str(((payload or {}).get("State") or {}).get("Status") or "running")
        state = RUNNING if status == "running" else EXITED
        self._registry.register(
            {
                "job_id": job_id,
                "kind": "exec" if name.startswith(_JOB_PREFIX) else "run",
                "state": state,
                "target": name or cid,
                "created_at": _utc_ts(),
                "identity": None,
                "reconciled": True,
                "exit_code": ((payload or {}).get("State") or {}).get("ExitCode"),
                "duration_ms": None,
                "bytes_out": 0,
                "bytes_err": 0,
                "buffers_lost": False,
            }
        )
        if state == RUNNING and self._adoption_slots is not None:
            self._adoption_slots.take()
        return 1

    def _reap(self, cid, name):
        if self._runner is not None:
            try:
                self._runner(["rm", "-f", cid])
            except Exception:
                return 0
        self._registry.register(
            {
                "job_id": cid,
                "kind": "run",
                "state": REAPED,
                "target": name or cid,
                "created_at": _utc_ts(),
                "identity": None,
                "reconciled": True,
                "exit_code": None,
                "duration_ms": None,
                "bytes_out": 0,
                "bytes_err": 0,
                "buffers_lost": False,
            }
        )
        return 1

    def reconcile(self):
        adopted = 0
        reaped = 0
        skipped = 0
        if self._runner is None:
            return (adopted, reaped, skipped)
        try:
            res = self._runner(self.PS_ARGV)
        except Exception:
            return (adopted, reaped, skipped)
        rc, stdout, stderr = self._norm(tuple(res))
        if rc != 0:
            return (adopted, reaped, skipped)
        rows = []
        for line in str(stdout or "").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except (TypeError, ValueError):
                skipped += 1
                continue
            if isinstance(row, dict):
                rows.append(row)
        for row in rows:
            if not isinstance(row, dict):
                continue
            cid = str(row.get("ID") or "")
            if not cid:
                continue
            name = self._container_name(row)
            labels = self._parse_labels(row.get("Labels"))
            job_id = labels.get("dockerctl.job_id")
            owned_name = name.startswith(_JOB_PREFIX) or name.startswith(_RUN_PREFIX)
            if owned_name and job_id:
                # adoptable: job_id label + BOTH owned name prefixes; the
                # owner label is guaranteed by the ps filter
                payload = self._inspect(cid)
                if payload is None:
                    self._registry.register(
                        {
                            "job_id": job_id,
                            "kind": "exec" if name.startswith(_JOB_PREFIX) else "run",
                            "state": LOST,
                            "target": name or cid,
                            "created_at": _utc_ts(),
                            "identity": None,
                            "reconciled": True,
                            "exit_code": None,
                            "duration_ms": None,
                            "bytes_out": 0,
                            "bytes_err": 0,
                            "buffers_lost": False,
                        }
                    )
                    adopted += 1
                    continue
                adopted += self._adopt(job_id, name, cid, payload)
            elif owned_name:
                # orphan of OUR OWN naming (owned prefix + owner label, no
                # job_id label) -> reaped via rm -f through the seam
                reaped += self._reap(cid, name)
            else:
                # label squat (foreign name, owner label may-or-may-not +
                # job_id label): never adopted, never reaped — left alone
                skipped += 1
        return (adopted, reaped, skipped)

    # ---- adoption slot watcher (P2R2 FIX 1) ----

    def start_watcher(self, interval_s, stop_event=None, release_terminal=True):
        """Start the adoption-slot watcher: ONE daemon thread (named
        "reconciler-watcher") looping stop_event.wait(interval_s) and, on
        each wake, running ONE bounded watcher pass (per-pass exceptions
        swallowed — never crash the loop). A stop_event=None watcher owns
        its own Event. release_terminal=False keeps the pass inspect-only
        (no registry transitions, no slot releases). Restarting on an
        already-live watcher is a no-op."""
        interval = max(float(interval_s), 0.001)
        if self._watch_thread is not None and self._watch_thread.is_alive():
            return
        self._watch_stop = stop_event if stop_event is not None else threading.Event()
        self._watch_interval = interval
        self._release_terminal = bool(release_terminal)
        self._watch_thread = threading.Thread(
            target=self._watch_loop, name="reconciler-watcher", daemon=True
        )
        self._watch_thread.start()

    def stop_watcher(self):
        """Stop the watcher: set the stop event and join the thread with a
        bounded join (interval + 1 s). Safe no-op when never started."""
        thread = self._watch_thread
        if self._watch_stop is not None:
            self._watch_stop.set()
        if thread is not None and thread.is_alive():
            thread.join(timeout=max(self._watch_interval, 0.0) + 1.0)
        self._watch_thread = None

    def _watch_loop(self):
        interval = self._watch_interval
        stop = self._watch_stop
        while not stop.wait(interval):
            try:
                self._watcher_pass()
            except Exception:
                pass  # a broken pass never kills the loop

    def _watcher_pass(self):
        """Bounded per-adoptee pass: inspect-only + registry update + slot
        release. Iterates registry rows with reconciled=True and state
        RUNNING; `docker inspect <target>` through the runner decides:
        rc != 0 -> container gone -> lost; rc == 0 with a non-running
        Status -> exited (+ exit_code from the payload when present).
        The transition + release happen in ONE critical section guarded by
        self._watched_lock with a CURRENT-state re-check, so a row flipped
        by someone else concurrently is not double-released."""
        if self._runner is None or self._registry is None:
            return
        for rec in self._registry.all_records():
            try:
                job_id = str(rec.get("job_id") or "")
                if not job_id or rec.get("reconciled") is not True:
                    continue
                if rec.get("state") != RUNNING:
                    continue  # only adopted RUNNING rows are handled
                target = rec.get("target")
                res = self._runner(["inspect", str(target or job_id)])
                rc, stdout, _stderr = self._norm(tuple(res))
                if rc != 0:
                    # container gone from the engine -> registered-lost
                    new_state, new_exit = LOST, None
                else:
                    payload = None
                    try:
                        parsed = json.loads(stdout)
                        if isinstance(parsed, list) and parsed:
                            payload = parsed[0]
                    except (TypeError, ValueError):
                        payload = None
                    status = str(
                        ((payload or {}).get("State") or {}).get("Status") or ""
                    )
                    if status == RUNNING:
                        continue  # still running: touch nothing
                    new_state = EXITED
                    new_exit = ((payload or {}).get("State") or {}).get("ExitCode")
                if not self._release_terminal:
                    continue  # inspect-only pass: observe, no mutations
                with self._watched_lock:
                    cur = self._registry.get(job_id)
                    if cur is None or cur.get("state") != RUNNING:
                        # already flipped (by another pass or by the api):
                        # never release twice for the same job_id
                        continue
                    fields = {"state": new_state}
                    if new_state == EXITED:
                        fields["exit_code"] = new_exit
                    self._registry.update(job_id, **fields)
                    if self._adoption_slots is not None:
                        self._adoption_slots.release()
            except Exception:
                continue  # per-row best effort; the loop stays alive
