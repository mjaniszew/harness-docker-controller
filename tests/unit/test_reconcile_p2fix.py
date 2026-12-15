# P2 fix round WP1 RED tests (fix-spec item 5): reconcile reap/adoption/skip
# tightening, in a NEW file to keep tests/unit/test_jobs_registry.py small
# (the fix-spec allows either location).
#
# Binding contracts pinned here (WP2 implements in dockerctl.jobs):
#   - Reconciler.reconcile() -> (adopted, reaped, skipped)  (RETURN SHAPE
#     CHANGE from the current 2-tuple).
#   - Reap requires name-prefix AND label BOTH: only names starting with
#     `dockerctl-run-` or `dockerctl-job-` that carry the owner label AND are
#     not adoptable are reaped. A labeled container whose name LACKS the
#     owned prefixes (label squat, e.g. `nginx-web`, or a job_id-labeled
#     `myapp-evil`) is NOT reaped and NOT adopted — LEFT ALONE, counted as
#     skipped. (Reproduced by the reviewer with those exact names.)
#   - Adoption keyed off the dockerctl.job_id label + BOTH owned prefixes:
#     adopt `dockerctl-job-*` (kind exec) OR `dockerctl-run-*` (kind run); at
#     boot inspect a RUNNING adoptee takes one anonymous adoption slot; a
#     terminal adoptee takes none.
#   - jobs.AdoptionSlots: thread-safe counter, methods take(), release()
#     (floor 0) and a `count` property; Reconciler(runner, registry,
#     adoption_slots=None).
#   - Runner stubs in NEW tests return 3-tuples (rc, stdout, stderr) per the
#     item 7.3 binding; the Reconciler ps/inspect call sites must normalize
#     2- or 3-tuple runner results in WP2.
#
# Repo convention: dockerctl imports INSIDE test functions (RED-first).

import json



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


def _make_runner(recorded, ps_rows, inspects):
    # 3-tuple stub keyed on argv[:1]: "ps" -> docker-ps JSON list; "inspect"
    # -> container inspect payload keyed by ps-visible ID or name.
    def runner(argv):
        recorded.append(list(argv))
        if argv[:1] == ["ps"]:
            return (0, _ndjson(ps_rows), "")
        if argv[:1] == ["inspect"]:
            target = argv[-1].lstrip("/")
            data = inspects.get(argv[-1]) or inspects.get(target)
            if data is None:
                return (1, "", "no such object: %s" % argv[-1])
            return (0, json.dumps([data]), "")
        return (1, "", "unsupported argv: %r" % (argv,))

    return runner


def test_reconcile_label_squat_rows_are_skipped_not_reaped():
    # Item 5.1/5.5: labeled containers WITHOUT an owned name prefix are label
    # squats (nginx-web with only the owner label; myapp-evil even WITH a
    # job_id label): no rm recorded for either, no registry rows created,
    # counted as skipped -> return (0, 0, 2).
    from dockerctl.jobs import JobRegistry, Reconciler

    recorded = []
    ps_rows = [
        _ps_entry("ctr-squat-1", "nginx-web"),
        _ps_entry("ctr-squat-2", "myapp-evil", job_label="jid-squat"),
    ]
    registry = JobRegistry()
    reconciler = Reconciler(_make_runner(recorded, ps_rows, {}), registry)
    result = reconciler.reconcile()
    assert result == (0, 0, 2), "squat rows must be skipped, got %r" % (result,)
    assert all(argv[:1] != ["rm"] for argv in recorded), recorded
    assert registry.all_records() == [], recorded


def test_reconcile_run_kind_adoption_takes_slot():
    # Item 5.2: run-kind containers are adoptable again — `dockerctl-run-*`
    # WITH a job_id label is adopted (kind run, state from boot inspect,
    # reconciled=True) and a RUNNING adoptee occupies one anonymous adoption
    # slot (adoption_slots.count == 1).
    from dockerctl.jobs import AdoptionSlots, JobRegistry, Reconciler

    recorded = []
    ps_rows = [
        _ps_entry("ctr-run-adopt", "dockerctl-run-abc12345", job_label="jid-run"),
    ]
    inspects = {
        "ctr-run-adopt": {
            "Name": "/dockerctl-run-abc12345",
            "State": {"Status": "running", "ExitCode": 0},
        },
    }
    slots = AdoptionSlots()
    registry = JobRegistry()
    reconciler = Reconciler(
        _make_runner(recorded, ps_rows, inspects), registry, adoption_slots=slots
    )
    result = reconciler.reconcile()
    assert result == (1, 0, 0), result

    adopted = registry.get("jid-run")
    assert adopted is not None, "dockerctl-run-* orphan was not adopted"
    assert adopted["state"] == "running"
    assert adopted["kind"] == "run"
    assert adopted.get("reconciled") is True
    assert slots.count == 1
    assert all(argv[:1] != ["rm"] for argv in recorded), recorded


def test_reconcile_exec_kind_adoption_and_slot_floor():
    # Item 5.2 + 5.4: `dockerctl-job-*` adoptees are kind exec; an adopted
    # job observed TERMINAL at boot inspect (exited) takes NO slot; the
    # slots object itself: take() increments, release() decrements, floor 0.
    from dockerctl.jobs import AdoptionSlots, JobRegistry, Reconciler

    recorded = []
    ps_rows = [
        _ps_entry("ctr-exec-adopt", "dockerctl-job-zz", job_label="jid-exec"),
    ]
    inspects = {
        "ctr-exec-adopt": {
            "Name": "/dockerctl-job-zz",
            "State": {"Status": "exited", "ExitCode": 0},
        },
    }
    slots = AdoptionSlots()
    registry = JobRegistry()
    reconciler = Reconciler(
        _make_runner(recorded, ps_rows, inspects), registry, adoption_slots=slots
    )
    result = reconciler.reconcile()
    assert result == (1, 0, 0), result

    adopted = registry.get("jid-exec")
    assert adopted is not None, "dockerctl-job-* labeled live job was not adopted"
    assert adopted["kind"] == "exec", adopted
    assert adopted["state"] == "exited"
    assert adopted.get("reconciled") is True
    # The adopted job is observed terminal -> it must NOT hold a slot.
    assert slots.count == 0
    # Direct slot semantics: take() increments, release() decrements, floor 0.
    slots.take()
    assert slots.count == 1
    slots.release()
    assert slots.count == 0
    slots.release()
    assert slots.count == 0  # floor at zero, never negative


def test_adoption_slots_thread_safety_smoke():
    # Item 5.4: 10 threads x take() -> count 10 (internal lock).
    import threading

    from dockerctl.jobs import AdoptionSlots

    slots = AdoptionSlots()
    barrier = threading.Barrier(10)

    def worker():
        barrier.wait(timeout=10)
        slots.take()

    threads = [threading.Thread(target=worker) for _ in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert slots.count == 10
    for _ in range(10):
        slots.release()
    assert slots.count == 0
    slots.release()
    assert slots.count == 0  # release() floor of 0
