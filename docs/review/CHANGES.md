# Changes made by the review-test task (2026-12-15)

Scope agreed with the user: review, RED tests and real e2e only. **No production code was changed**
(dockerctl/, client/, hermes/, packaging/, install.sh, confirm_helper.py and config/ are untouched).
Existing tests and conftest files are also untouched.

## Added

| Path | What |
|---|---|
| docs/review/ARCHITECTURE-REVIEW.md | Components, data flow, trust boundaries, deployment model (incl. macOS/Docker Desktop) |
| docs/review/CODE-REVIEW.md | Findings RV-01..RV-28 with severity, evidence, recommendation, testability |
| docs/review/REQUIREMENTS-GAP.md | Requirements R1-R4 vs implementation; target API; pydantic-ai harness integration sketch |
| docs/review/TEST-REPORT.md | Baseline run, RED tests, real e2e results, final verification |
| docs/review/e2e/*.log | Logged API requests/responses from the real Docker e2e run (force-added: `*.log` is git-ignored) |
| tests/e2e/ | `run_e2e.sh` + `scenarios.py` + README: real Docker e2e harness with full cleanup |
| tests/review/ | 65 strict-xfail RED tests (one file per RV), docker-spawn guard conftest, helpers, README |
| docs/tasks/01..09-*.md, docs/tasks/README.md | Follow-up tasks in the review-test.md structure, with index + execution order |
| docs/OVERVIEW.md | One pointer line to docs/review/ |

## Deviations / notes

- **docs/tasks/ is not committed.** Your uncommitted `.gitignore` change ignores `docs/tasks`, and that was
  respected. The task files exist on disk only.
- **Tests ran in throwaway `python:3.13-slim` containers**, because pytest is not installed on the host and the
  task forbids installs. Openssl and pytest were installed inside the containers and discarded with them.
- **The e2e daemon runs as a host-networked container, not the systemd unit.** The systemd unit can't run on
  macOS (RV-27), and as written it couldn't reach the docker socket anyway (RV-04).
- **RV-22 (fully buffered streams) has no RED test.** The fix design is open (see task 06).
- **Some RED tests encode the proposed API** (RV-09/10/18/23 route and method names from REQUIREMENTS-GAP.md).
  Adjust them if the implementation chooses different names.
- **No UI exists**, so the proof of work is the API response logs, not screenshots.

## How to re-run

    # unit + contract + RED (throwaway container)
    docker run --rm -v "$PWD":/src:ro python:3.13-slim bash -c \
      'apt-get update -qq; apt-get install -y -qq openssl; pip install -q pytest; cp -r /src /work; cd /work; pytest -q tests'
    # show the defects
    ... pytest -q --runxfail tests/review
    # real e2e against Docker (cleans up after itself)
    tests/e2e/run_e2e.sh
