#!/usr/bin/env bash
# T3 user-run-on-host integration checks — FIRST-PASS SKELETON (WP1).
#
# These checks are row-scoped T3 work: they run on the HOST with a REAL
# docker daemon inside the agent's own containers (they deliberately do NOT
# run under pytest and MUST NOT import dockerctl). Finalized in P3/P4.
#
# TODO(P3/T3): row 37 — user-run-on-host: exec into a real bob-the-agent
#   container through the daemon over the operable network.
# TODO(P3/T3): row 38 — user-run-on-host: run an ephemeral container pinned
#   to the operable network; verify auto-removal after exit.
# TODO(P3/T3): row 39 — user-run-on-host: tail container logs end-to-end.
# TODO(P3/T3): row 43 — user-run-on-host: concurrency/rate-limit behavior
#   under real parallel load from the host.
# TODO(P3/T3): row 44 — user-run-on-host: reconcile/reap of orphaned
#   dockerctl-labeled containers on the real engine.

set -euo pipefail

echo "dockerctl T3 integration skeleton"
echo "This script expects the host environment: a real docker daemon, the"
echo "dockerctl service deployed on its operable network, and host-side"
echo "credentials. It currently implements no checks."

# TODO(P3/T3): replace with actual host-env preconditions (docker reachable,
# dockerctl daemon reachable, TLS material present).

echo "Would run T3 rows: 37, 38, 39, 43, 44 (all pending — see TODOs above)."
exit 0
