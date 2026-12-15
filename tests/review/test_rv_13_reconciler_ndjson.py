"""RV-13: the reconciler cannot parse real ``docker ps`` (NDJSON) output and
omits ``-a``.

Correct behaviour: one JSON object per line is parsed; exited/created
orphans are included via ``ps -a``.
"""

import json

import pytest

XF = pytest.mark.xfail(
    strict=True,
    reason="RV-13: reconciler NDJSON parse + missing -a -> docs/tasks/06-runtime-robustness.md",
)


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


@XF
def test_reconcile_parses_ndjson_rows():
    from dockerctl.jobs import JobRegistry, Reconciler

    recorded = []
    result = Reconciler(_runner(recorded), JobRegistry()).reconcile()
    assert tuple(result) == (1, 1, 0), (result, recorded)


@XF
def test_reconcile_ps_includes_all_states():
    from dockerctl.jobs import JobRegistry, Reconciler

    recorded = []
    Reconciler(_runner(recorded), JobRegistry()).reconcile()
    ps = [a for a in recorded if a[:1] == ["ps"]]
    assert ps and ("-a" in ps[0] or "--all" in ps[0]), ps
