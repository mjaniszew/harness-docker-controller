"""Docker network membership cache via docker CLI inspect (stdlib only)."""

import json
import subprocess
import time


class NetworkInspectFailed(Exception):
    pass


def _default_runner(argv):
    try:
        proc = subprocess.run(
            ["docker", *argv], capture_output=True, text=True, timeout=10
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        raise NetworkInspectFailed("docker CLI execution failed: %r" % (exc,)) from exc
    return proc.returncode, proc.stdout, proc.stderr


def _normalize_runner_result(res):
    """Accept 2-tuple (legacy stubs) or 3-tuple (rc, stdout, stderr) runners."""
    if len(res) == 2:
        return (res[0], res[1], "")
    return (res[0], res[1], res[2])


class NetworkScope:
    """Caches gateway IPs + member IPs of accept_from networks (source of gate)."""

    def __init__(self, networks_cfg, runner=None):
        self._accept_from = list(networks_cfg.accept_from)
        self._operable = set(networks_cfg.operable)
        self._cache_refresh_s = int(getattr(networks_cfg, "cache_refresh_s", 15) or 0)
        self._refresh_on_miss = bool(getattr(networks_cfg, "refresh_on_miss", True))
        self._runner = runner if runner is not None else _default_runner
        self._gateway_by_net = {}
        self._members_by_net = {}
        self._resolved = set()
        self._last_refresh = 0.0

    def _run(self, argv):
        return self._runner(argv)

    def _inspect_payload(self, argv, what):
        res = self._run(argv)
        rc, stdout, stderr = _normalize_runner_result(tuple(res))
        if rc != 0:
            # typed-error matching over BOTH streams: "no such object" in
            # stdout OR stderr identifies the engine-absent case (the API
            # gate maps it to 404 container_not_found); anything else stays
            # a generic inspect failure (503 network_inspect_failed).
            raise NetworkInspectFailed(
                "%s failed: rc=%s out=%r err=%r"
                % (what, rc, str(stdout)[:200], str(stderr)[:200])
            )
        try:
            payload = json.loads(stdout)
            if not isinstance(payload, list) or len(payload) != 1:
                raise ValueError("expected single-object JSON list")
            return payload[0]
        except (TypeError, ValueError, KeyError, IndexError) as exc:
            raise NetworkInspectFailed("%s returned unparseable JSON: %s" % (what, exc))

    def refresh_accept(self):
        """Re-resolve every accept_from network; any failure fails closed."""
        gateways = {}
        members = {}
        resolved = set()
        for net in self._accept_from:
            payload = self._inspect_payload(
                ["network", "inspect", net], "docker network inspect %s" % net
            )
            gw_ips = []
            for ipam in (payload.get("IPAM") or {}).get("Config") or []:
                gw = ipam.get("Gateway")
                if gw:
                    gw_ips.append(str(gw))
            net_members = {}
            for cid, entry in (payload.get("Containers") or {}).items():
                if not isinstance(entry, dict):
                    continue
                name = entry.get("Name")
                for key in ("IPv4Address", "IPv6Address"):
                    addr = entry.get(key)
                    if not addr:
                        continue
                    ip = str(addr).split("/")[0]
                    net_members[ip] = (cid, name)
            gateways[net] = gw_ips
            members[net] = net_members
            resolved.add(net)
        self._gateway_by_net = gateways
        self._members_by_net = members
        self._resolved = resolved
        self._last_refresh = time.monotonic()
        return resolved

    def gateways(self):
        return [
            gw
            for net in self._accept_from
            for gw in self._gateway_by_net.get(net, [])
        ]

    def derive_listeners(self):
        for net in self._accept_from:
            if net not in self._resolved or not self._gateway_by_net.get(net):
                raise NetworkInspectFailed(
                    "accept_from network %r unresolved; refusing to derive listeners" % net
                )
        listeners = []
        seen = set()
        for gw in self.gateways():
            if gw in ("0.0.0.0", "::"):
                raise NetworkInspectFailed(
                    "refuses gateway %r; never listen on the unspecified address" % gw
                )
            if gw not in seen:
                seen.add(gw)
                listeners.append(gw)
        return listeners

    def _lookup(self, ip):
        for net in self._accept_from:
            hit = self._members_by_net.get(net, {}).get(ip)
            if hit is not None:
                cid, name = hit
                return (net, cid, name)
        return None

    def resolve_peer(self, ip):
        hit = self._lookup(ip)
        if hit is not None:
            return hit
        if self._refresh_on_miss:
            if time.monotonic() - self._last_refresh >= max(self._cache_refresh_s, 0.01):
                self.refresh_accept()  # NetworkInspectFailed propagates (fail-closed)
            hit = self._lookup(ip)
        return hit

    def resolve_target_networks(self, container_name):
        payload = self._inspect_payload(
            ["inspect", container_name], "docker inspect %s" % container_name
        )
        try:
            networks = (payload.get("NetworkSettings") or {}).get("Networks") or {}
            return set(networks.keys())
        except (TypeError, ValueError, AttributeError) as exc:
            raise NetworkInspectFailed(
                "docker inspect %s returned unparseable JSON: %s" % (container_name, exc)
            )

    def is_operable(self, networks):
        return bool(set(networks) & self._operable)

    def check_target_operable(self, container_name):
        """(member, networks) for a target container; fail-closed on inspect."""
        networks = self.resolve_target_networks(container_name)
        return (self.is_operable(networks), set(networks))
