# tests/review: RED tests for the code review

One file per finding in `docs/review/CODE-REVIEW.md`:
`test_rv_<NN>_<slug>.py`. Each test asserts the correct (fixed) behaviour, so
on the current code every test fails for the reason the finding describes.

## Convention

- Every test carries
  `@pytest.mark.xfail(strict=True, reason="RV-NN: <short> -> docs/tasks/<task-file>")`.
  The reason names the task file that owns the fix.
- A normal run must show only `xfailed`: 0 passed, 0 xpassed, 0 errors.
- When a task fixes an RV, remove that RV's xfail markers in the same change.
  The tests then run as normal regression tests.
- `XPASS(strict)` = the behaviour is fixed but the marker was left in. With
  `strict=True` this fails the run. Remove the marker.
- To check that each test still fails for the defect itself (and not because
  of an import error or a broken fixture), run with xfail disabled:

      pytest -p no:cacheprovider --runxfail tests/review -rf

## Hermeticity

These tests never talk to the real Docker daemon.

- `conftest.py` blocks any in-process `subprocess.Popen` whose program is
  `docker`.
- Executors use fake runners, and the Api uses a supervisor factory that
  records the argv but never spawns anything (`_rv_helpers.py`).
- The shell-script tests (`install.sh --dry-run`, `dockerctl-watchdog.sh`)
  and the RV-19 child pytest put recording `docker`/`openssl`/`flock`/...
  shims first on `PATH`. Everything they write goes to `tmp_path`.
- RV-15 binds a TLS listener on 127.0.0.1 with a throwaway cert. It is
  skipped when the `openssl` CLI is missing.

Run them as in docs/review/TEST-REPORT.md section 2, inside a throwaway
`python:3.13-slim` container.
