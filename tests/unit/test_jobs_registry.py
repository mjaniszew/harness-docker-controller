# WP1 RED tests: plan §6 P2 matrix rows 33-35 unit surface (job registry +
# reconcile engine).
#
# Binding contract pinned here (WP2 implements):
#   - dockerctl.jobs.JobRegistry
#       .register(job)  (dict record with fields job_id, kind, state, target,
#                        created_at, identity)
#       .active_for(identity) -> list of that identity's NON-terminal jobs
#           (terminal states: exited, cancelled, reaped, lost)
#       .get(job_id) -> record or None
#   - dockerctl.jobs.Reconciler(runner, registry).reconcile()
#       Runs `docker ps --filter label=dockerctl.owner=dockerctl --format
#       {{json .}}` via the injected runner (stub keyed on argv[:1]==["ps"]
#       returning a JSON list of {ID, Labels, Names, State} payloads; Labels
#       is the docker-ps comma-joined string). Each candidate is then
#       inspected (argv[:1] == ["inspect"]).
#       Naming rule pinned by these tests:
#         * a live container named `dockerctl-job-*` carrying
#           dockerctl.job_id=<id> is ADOPTED: a registry record keyed by the
#           label job_id is created with state "running" and reconciled=True.
#         * any other labeled leftover (legacy `dockerctl-run-*` naming, no
#           job_id label) is an ORPHAN: reaped via `docker rm -f` with the
#           ps-visible container ID, and a terminal record keyed by that
#           container ID gets state "reaped".
#
# Repo convention: dockerctl imports INSIDE test functions (RED-first).

import json



def _ndjson(rows):
    """Task 06 (RV-13): real `docker ps --format {{json .}}` is NDJSON (one
    object per line), never one JSON list - the old fixture masked the bug."""
    if isinstance(rows, list):
        return "".join(json.dumps(r) + "\n" for r in rows)
    return json.dumps(rows)

def _job(job_id, identity, state="running", kind="exec"):
    return {
        "job_id": job_id,
        "kind": kind,
        "state": state,
        "target": "bob-the-agent",
        "created_at": "2026-11-30T00:00:00Z",
        "identity": identity,
    }


def test_row33_jobs_list_own_active():
    # Row 33: active_for(identity) returns ONLY that identity's
    # non-terminal jobs; every terminal state is filtered out.
    from dockerctl.jobs import JobRegistry

    registry = JobRegistry()
    id_a = "config:aaaa"
    id_b = "config:bbbb"

    j1 = _job("j1", id_a)
    j2 = _job("j2", id_a, kind="run")
    j3 = _job("j3", id_a, state="exited")
    j4 = _job("j4", id_b)
    for job in (j1, j2, j3, j4):
        registry.register(job)
    for state in ("cancelled", "reaped", "lost"):
        registry.register(_job("j-%s" % state, id_a, state=state))

    active = registry.active_for(id_a)
    assert {rec["job_id"] for rec in active} == {"j1", "j2"}
    # The other identity's job is never listed for identity A.
    assert all(rec["identity"] == id_a for rec in active)

    registry.register(_job("j5", id_b, state="exited"))
    assert {rec["job_id"] for rec in registry.active_for(id_b)} == {"j4"}


def _ps_entry(cid, name, job_label=None, state="running"):
    labels = ["dockerctl.owner=dockerctl"]
    if job_label is not None:
        labels.insert(0, "dockerctl.job_id=%s" % job_label)
    return {"ID": cid, "Names": "/" + name, "State": state, "Labels": ",".join(labels)}


def _reconcile_runner(recorded):
    # Stub keyed on argv[:1]: "ps" -> docker-ps JSON list; "inspect" ->
    # container inspect payload (accepted keyed by ID or name).
    ps_payload = [
        _ps_entry("ctr-job-1", "dockerctl-job-abc123", job_label="jid-1"),
        _ps_entry("ctr-orp-1", "dockerctl-run-orphan1"),
    ]
    inspects = {
        "ctr-job-1": {
            "Name": "/dockerctl-job-abc123",
            "State": {"Status": "running", "ExitCode": 0},
        },
        "ctr-orp-1": {
            "Name": "/dockerctl-run-orphan1",
            "State": {"Status": "running", "ExitCode": 0},
        },
    }

    def runner(argv):
        recorded.append(list(argv))
        if argv[:1] == ["ps"]:
            return (0, _ndjson(ps_payload))
        if argv[:1] == ["inspect"]:
            target = argv[-1].lstrip("/")
            data = inspects.get(argv[-1]) or inspects.get(target)
            if data is None:
                return (1, "no such object: %s" % argv[-1])
            return (0, json.dumps([data]))
        return (1, "unsupported argv: %r" % (argv,))

    return runner


def _run_reconcile():
    from dockerctl.jobs import JobRegistry, Reconciler

    recorded = []
    registry = JobRegistry()
    reconciler = Reconciler(_reconcile_runner(recorded), registry)
    reconciler.reconcile()
    return registry, recorded


def test_row34_reconcile_adopts_labeled_jobs():
    # Row 34: the reconcile engine walks the ps/inspect payloads via the
    # injected runner and ADOPTS the labeled live job: a registry record
    # keyed dockerctl.job_id=jid-1 exists with state "running".
    registry, _recorded = _run_reconcile()

    adopted = registry.get("jid-1")
    assert adopted is not None, "labeled live job was not adopted"
    assert adopted["state"] == "running"
    assert adopted.get("reconciled") is True


def test_row35_reconcile_reaps_run_orphan():
    # Row 35: the dockerctl-run-* orphan is reaped — the runner recorded
    # ["rm", "-f", "<orphan container id>"] and the registry carries a
    # terminal "reaped" record keyed by that container ID. The live job
    # container must NOT be removed.
    registry, recorded = _run_reconcile()

    assert ["rm", "-f", "ctr-orp-1"] in recorded
    assert all(argv != ["rm", "-f", "ctr-job-1"] for argv in recorded)

    reaped = registry.get("ctr-orp-1")
    assert reaped is not None, "no registry record for the reaped orphan"
    assert reaped["state"] == "reaped"
