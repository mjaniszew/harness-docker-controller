"""Test-only contract daemon launcher (task 08, RV-20).

    python -m tests.contract.contract_daemon --config <ini>

Production `python -m dockerctl.dockerctl` has NO contract mode and refuses
to boot when any DOCKERCTL_FAKE_* / DOCKERCTL_COMPOSE_* / DOCKERCTL_CONTRACT_*
variable is set. Contract tests run the SAME Daemon class through this
launcher instead, injecting the fakes from tests/fakes.py explicitly:

- FakeNetRunner (state file from DOCKERCTL_FAKE_NET_STATE) as the docker runner
  for the network scope, executor and reconciler;
- ShimSupervisorFactory: records the real exec/compose argv (optional
  sup_probe.jsonl and compose-call probe) and runs a Python shim instead;
- loopback-only listeners and a trusted X-Override-Source-IP header so tests
  can simulate container peers;
- the minimal contract allow sets (exec true/echo/sleep, image bob-the-agent);
- synchronous /v1/run epilogues (deterministic assertions).
"""

import argparse
import os
import sys

from dockerctl.config import ArgvRules, build_argv_rules, load_config
from dockerctl.dockerctl import Daemon

from tests.fakes import FAKE_NET_STATE_ENV, FakeNetRunner, ShimSupervisorFactory

SUP_PROBE_ENV = "DOCKERCTL_CONTRACT_SUP_PROBE"   # "1" -> <state_dir>/sup_probe.jsonl
COMPOSE_CALLS_ENV = "DOCKERCTL_COMPOSE_CALLS"    # path of the compose-call probe
PEER_OVERRIDE_HEADER = "x-override-source-ip"


def contract_cfg(cfg):
    """Contract fixtures ship no [argv_rules]/[images]; add the minimal set."""
    rules = getattr(cfg, "argv_rules", None) or ArgvRules()
    extra = build_argv_rules({"exact": "true", "prefix": "echo\nsleep"})
    cfg.argv_rules = ArgvRules(list(rules.exact) + list(extra.exact),
                               list(rules.prefix) + list(extra.prefix))
    cfg.images.allow = sorted(set(cfg.images.allow or []) | {"bob-the-agent"})
    return cfg


def build_daemon(cfg, env=None):
    env = os.environ if env is None else env
    probe = None
    if env.get(SUP_PROBE_ENV) == "1":
        probe = os.path.join(cfg.server.state_dir, "sup_probe.jsonl")
    return Daemon(
        contract_cfg(cfg),
        runner=FakeNetRunner(env.get(FAKE_NET_STATE_ENV)),
        supervisor_factory=ShimSupervisorFactory(
            sup_probe_path=probe, compose_calls_path=env.get(COMPOSE_CALLS_ENV)),
        listen_hosts=["127.0.0.1"],
        peer_override_header=PEER_OVERRIDE_HEADER,
        sync_run_epilogue=True,
    )


def main(argv=None):
    parser = argparse.ArgumentParser(prog="contract_daemon")
    parser.add_argument("--config", required=True)
    args = parser.parse_args(argv)
    daemon = build_daemon(load_config(args.config))
    return daemon.start()


if __name__ == "__main__":
    sys.exit(main())
