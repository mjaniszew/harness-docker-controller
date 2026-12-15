"""RV-13: the reconciler cannot parse real ``docker ps`` (NDJSON) output and
omits ``-a``.

Correct behaviour: one JSON object per line is parsed; exited/created
orphans are included via ``ps -a``.
"""

import json

import pytest



def _row(cid, name, job=None):
    labels = ["dockerctl.owner=dockerctl"] + (["dockerctl.job_id=%s" % job] if job else [])
    return {"ID": cid, "Names": name, "State": "exited", "Labels": ",".join(labels)}


def _runner(recorded):
    rows = [_row("c-orphan", "dockerctl-run-deadbeef"),
            _row("c-adopt", "dockerctl-job-cafebabe", job="jid-1")]

    def runner(argv):
        recorded.append(list(argv))
        if argv[:1] == ["ps"]:
            return (0, "\n".join(json.dumps(r) for r in rows) + "\n", "")
        if argv[:1] == ["inspect"]:
            return (0, json.dumps([{"State": {"Status": "running", "ExitCode": 0}}]), "")
        if argv[:1] == ["rm"]:
            return (0, "", "")
        return (1, "", "unsupported")

    return runner


def test_reconcile_parses_ndjson_rows():
    from dockerctl.jobs import JobRegistry, Reconciler

    recorded = []
    result = Reconciler(_runner(recorded), JobRegistry()).reconcile()
    assert tuple(result) == (1, 1, 0), (result, recorded)


def test_reconcile_ps_includes_all_states():
    from dockerctl.jobs import JobRegistry, Reconciler

    recorded = []
    Reconciler(_runner(recorded), JobRegistry()).reconcile()
    ps = [a for a in recorded if a[:1] == ["ps"]]
    assert ps and ("-a" in ps[0] or "--all" in ps[0]), ps


def test_reconcile_leaves_agent_sandboxes_alone():
    """Task 03 sandboxes (dockerctl-sbx-*, owner label, no job id) are
    agent-owned: never reaped or adopted on a daemon restart."""
    from dockerctl.jobs import JobRegistry, Reconciler

    recorded = []
    rows = [{"ID": "c-sbx", "Names": "dockerctl-sbx-e2e", "State": "running",
             "Labels": "dockerctl.owner=dockerctl,dockerctl.kind=sandbox"}]

    def runner(argv):
        recorded.append(list(argv))
        if argv[:1] == ["ps"]:
            return (0, "".join(json.dumps(r) + "\n" for r in rows), "")
        return (0, "", "")

    assert tuple(Reconciler(runner, JobRegistry()).reconcile()) == (0, 0, 1)
    assert not [a for a in recorded if a[:1] == ["rm"]], recorded
