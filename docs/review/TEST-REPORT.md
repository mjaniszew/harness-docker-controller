# Test report: review-test task

Date: 2026-12-15. Host: macOS (Darwin 27), Docker Engine 29.4.3 (Docker Desktop).
Nothing was installed on the host. Every run used a throwaway `python:3.13-slim`
container (`--rm`) with the repo mounted read-only and copied to `/work`.

## 1. Baseline: existing suite, unmodified

Command:

    docker run --rm -v "$PWD":/src:ro -e PYTHONDONTWRITEBYTECODE=1 python:3.13-slim bash -c \
      'apt-get install -y openssl; pip install pytest; cp -r /src /work && cd /work && pytest -q -p no:cacheprovider -rfEs'

Toolchain: Python 3.13.18, pytest 9.2.0, OpenSSL 3.5.10.

Result: **219 passed, 5 failed, 3 skipped** (46.75 s).

| Failed test | Error |
|---|---|
| tests/unit/test_p3fix_M8_yaml_failclosed.py::test_M8_api_clean_file_still_202 | 500 internal_error "job spawn failed" |
| tests/unit/test_p3fix_M8_yaml_failclosed.py::test_M8_api_absent_file_still_202 | same |
| tests/unit/test_p3fix_M8_yaml_failclosed.py::test_M8_miniparser_parity_api_controls_202[clean] | same |
| tests/unit/test_p3fix_M8_yaml_failclosed.py::test_M8_miniparser_parity_api_controls_202[absent] | same |
| tests/unit/test_p3fix_blocker1_argv.py::test_blocker1_real_mode_recorded_argv_full_shape | same |

Skipped: 3 × tests/integration/test_p3_user_run_scaffold.py ("T3 user-run-on-host; never faked in CI").

### Root cause of the 5 failures (verified)

These tests run the API with `contract=False`, so they take the real job-spawn path
and `Popen` a real `docker compose ... up -d` (dockerctl/api_compose_confirm.py:371/387).
The test container has no `docker` binary, so the spawn fails.
Rerunning with a stub `docker` (`#!/bin/sh exit 0`) on PATH: **31 passed** for both files.

The impact goes beyond a flaky dependency. On a developer machine that does have
Docker (like this one), these "unit" tests send real `docker compose up -d` commands
to the developer's real Docker daemon. They are recorded as a finding in CODE-REVIEW.md (test hygiene).
