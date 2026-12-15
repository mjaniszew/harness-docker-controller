#!/usr/bin/env bash
# examples/client_examples.sh -- safe, self-documenting usage examples for
# the dockerctl agent-side client (see docs/RUNBOOK.md sections A, F, K, L).
#
# Run from the repo root:  bash examples/client_examples.sh
#
# Safety notes:
#   - Read-only by default (health, version, jobs, containers). The
#     mutating calls below are printed as COMMENTS only (copy them
#     deliberately); every mutating subcommand carries an Idempotency-Key.
#   - No secrets echoed: the CLI and the tool wrapper never print token or
#     Authorization material, and this script only echoes their structured
#     output (status/error/guidance/degraded fields).
#   - Env defaults below use placeholders; override them per environment.
set -euo pipefail

# Configuration defaults (override via environment before running):
#   DOCKERCTL_BASE_URL      daemon base URL  (https://GATEWAY-HOST:8443)
#   DOCKERCTL_SECRETS_DIR   read-only secrets directory (token + ca.crt)
#   DOCKERCTL_CA_FILE       CA bundle for TLS verification
#   DOCKERCTL_TOKEN         explicit bearer token (prefer secrets_dir; the
#                           token file is re-read on EVERY attempt, so the
#                           env var must never carry rotated-in tokens)
: "${DOCKERCTL_BASE_URL:=https://GATEWAY-HOST:8443}"
: "${DOCKERCTL_SECRETS_DIR:=/run/secrets/dockerctl}"
: "${DOCKERCTL_CA_FILE:=${DOCKERCTL_SECRETS_DIR}/ca.crt}"
export DOCKERCTL_BASE_URL DOCKERCTL_SECRETS_DIR DOCKERCTL_CA_FILE

# CLI location: the repo's client/dockerctl (in an agent image the two
# stdlib-only files client/dockerctl + client/dockerctl_client.py are
# copied together as a standalone `dockerctl`).
DOCKERCTL="${DOCKERCTL_CLI:-client/dockerctl}"

# --------------------------------------------------------------------------
# (a) Health check -- WHEN: routine liveness probe from a member container
#     (RUNBOOK section A step 7). Prints {"status": 200, "body": ...} on
#     success; structured JSON on stderr with exit 1 on failure.
#     Tuning flags go BEFORE the subcommand, e.g.
#     --timeout-s 5 --max-retries 2 --backoff-s 0.5 --backoff-max-s 8
# --------------------------------------------------------------------------
echo "=== (a) health check ==="
"$DOCKERCTL" health

# --------------------------------------------------------------------------
# (b) Jobs list -- WHEN: inspecting the in-flight job registry (/v1/jobs)
#     after a run/exec to see what the daemon is currently tracking.
# --------------------------------------------------------------------------
echo "=== (b) jobs list ==="
"$DOCKERCTL" jobs

# --------------------------------------------------------------------------
# (c) Unreachable handling -- WHEN: diagnosing "API is unreachable"
#     (RUNBOOK section F) without a live daemon. This block deliberately
#     points the CLI at a non-listening address, captures the stderr JSON,
#     and prints the degraded/error/guidance fields the operator needs.
# --------------------------------------------------------------------------
echo "=== (c) unreachable handling (drill against a non-listening port) ==="
if stderr_json="$("$DOCKERCTL" --base-url https://127.0.0.1:1 jobs 2>&1 1>/dev/null)"; then
    echo "unexpected: jobs reported OK against a non-listening address"
    echo "$stderr_json"
else
    cli_status=$?
    echo "CLI exit status: $cli_status (1 = structured client failure)"
    echo "$stderr_json" | python3 -c '
import json, sys
doc = json.loads(sys.stdin.read() or "{}")
print("degraded:", doc.get("degraded"))
print("error.code:", (doc.get("error") or {}).get("code"))
print("error.message:", (doc.get("error") or {}).get("message"))
print("guidance:", doc.get("guidance"))
'
fi

# --------------------------------------------------------------------------
# (d) python snippet using hermes.dockerctl_tool.health -- WHEN: embedding
#     the thin tool wrapper inside an agent process (no policy added; the
#     returned dict mirrors ClientResult fields, guidance included).
# --------------------------------------------------------------------------
echo "=== (d) hermes.dockerctl_tool.health ==="
python3 - <<'PY'
import os
from hermes.dockerctl_tool import health

result = health(
    base_url=os.environ["DOCKERCTL_BASE_URL"],
    secrets_dir=os.environ.get("DOCKERCTL_SECRETS_DIR"),
    ca_file=os.environ.get("DOCKERCTL_CA_FILE"),
)
print("ok:", result["ok"])
print("degraded:", result["degraded"])
print("status:", result["status"])
print("attempts:", result["attempts"])
print("guidance:", result["guidance"])
PY

# --------------------------------------------------------------------------
# (e) env-var based configuration instead of flags -- WHEN: scripts and
#     systemd units that should not repeat CLI flags; every CLI flag has an
#     env counterpart (DOCKERCTL_BASE_URL/SECRETS_DIR/CA_FILE, see above),
#     and per-attempt tuning still goes via flags before the subcommand.
# --------------------------------------------------------------------------
echo "=== (e) env-var configuration (no flags) ==="
echo "DOCKERCTL_BASE_URL=${DOCKERCTL_BASE_URL}"
echo "DOCKERCTL_SECRETS_DIR=${DOCKERCTL_SECRETS_DIR}"
echo "DOCKERCTL_CA_FILE=${DOCKERCTL_CA_FILE}"
echo "running: \"\$DOCKERCTL\" health  (equivalent to --base-url/--secrets-dir/--ca-file flags)"
"$DOCKERCTL" health

# ---- full surface (task 04): read-only calls run, mutating ones are shown ----
"${DOCKERCTL}" version || true
"${DOCKERCTL}" containers || true
cat <<'EOF2'
# Mutating examples (run deliberately):
#   dockerctl exec bob-the-agent -- ls /workspace        # then: dockerctl exec-stream <job_id>
#   dockerctl run dctl-test:1 --ttl-s 120 -- pytest -q   # throwaway container in your network
#   dockerctl sandbox-create python:3.13-slim --name-suffix lab --argv '["sleep","3600"]'
#   dockerctl container-delete dockerctl-sbx-lab
#   dockerctl self-restart                               # then poll: dockerctl health
#   dockerctl self-update bob-the-agent:1.2.3            # 403 confirm_required -> host approves:
#       (host)  dockerctl-confirm approve <intent_id>
#   dockerctl confirm-redeem <intent_id>                 # -> confirmation_token
#   dockerctl self-update bob-the-agent:1.2.3 --confirmation-token <token>
EOF2

