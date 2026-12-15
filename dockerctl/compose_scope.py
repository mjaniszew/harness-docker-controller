"""Compose scoping (design SS8.4 + SS8.6 guardrails (c)/(d) + SS8.11):
pinned project, compose-file basename allowlist, action enum, the dangerous
classifier table, parsed-network validation BEFORE the executor, and the
compose argv builder that pins --project-directory. Stdlib only.

Error taxonomy: ComposeScopeError carries the API error code; api.py maps
it 1:1 (invalid_argument 400 / scope_denied 403).
"""

import hashlib
import json
import os
import re

PROJECT_PIN = "bob-the-agent"
LAST_GOOD_IMAGE_SERVICES = ("bob-the-agent",)

ACTION_ENUM = frozenset({"build", "up", "down", "restart", "logs"})

# SS8.6 guardrail (c): down is destructive; ANY up carrying an image field is
# a deploy/self-update regardless of pull (pull is orthogonal to the gate).
DANGEROUS = frozenset({"down"})

# P3fix major 8: the pinned API error code a PRESENT-but-unreadable compose
# file refuses with (mapped to 400 by the API layer).
COMPOSE_FILE_UNREADABLE = "compose_file_unreadable"

# P3fix major 8: anchor/alias/merge syntax the PROD fallback mini-parser
# cannot resolve (anchors `&name`, aliases `*name`, merge keys `<<:`).
_ANCHOR_ALIAS_RE = re.compile(
    r"^\s*<<"                          # merge key at line start
    r"|^\s*&"                          # anchor token at line start
    r"|^\s*\*"                         # alias token at line start
    r"|(?::\s|\[)\s*[*&][^\s\]\,]*",   # &anchor / *alias after ': ' or '['
)


class ComposeScopeError(Exception):
    """Validation failure with the pinned API error code (+ optional fields,
    e.g. {"service": ..., "key": ...} for model violations)."""

    def __init__(self, code, message, fields=None):
        super().__init__(message)
        self.code = str(code)
        self.fields = dict(fields or {})


def compose_doc_readability(doc, raw):
    """P3fix major 8: FAIL-CLOSED readability guard for a PRESENT compose
    file. Raises ComposeScopeError('compose_file_unreadable') when the
    file cannot yield a verifiable service-level network surface:
      - raw empty/whitespace-only (present but EMPTY content);
      - any non-comment line carrying anchor/alias/merge syntax (the prod
        mini-parser cannot resolve merges; conservative is safe — running
        the scan on raw in BOTH parse paths keeps PyYAML-available test
        semantics identical to the prod shape);
      - the parsed doc declares no `services:` section or declares it with
        ZERO service entries (service-level network surface unverifiable).
    ABSENT files never reach this guard (OSError -> empty doc upstream).
    Service entries WITHOUT network keys remain acceptable (today's
    semantics; no extra strictness beyond the review's scope)."""
    raw = raw if isinstance(raw, str) else str(raw or "")
    if not raw.strip():
        raise ComposeScopeError(
            COMPOSE_FILE_UNREADABLE,
            "compose file is present but empty; unverifiable network "
            "surface (fail-closed)",
        )
    for line in raw.splitlines():
        text = line.strip()
        if not text or text.startswith("#"):
            continue
        if _ANCHOR_ALIAS_RE.search(line):
            raise ComposeScopeError(
                COMPOSE_FILE_UNREADABLE,
                "compose file uses anchor/alias/merge syntax (the fallback "
                "parser cannot resolve it); refused fail-closed",
            )
    doc = doc if isinstance(doc, dict) else {}
    services = doc.get("services")
    if not isinstance(services, dict) or not services:
        raise ComposeScopeError(
            COMPOSE_FILE_UNREADABLE,
            "compose file declares no services; unverifiable network "
            "surface (fail-closed)",
        )
    return True


def validate_action(action):
    """Action enum enforcement (row 9): bogus actions -> invalid_argument."""
    if not isinstance(action, str) or action not in ACTION_ENUM:
        raise ComposeScopeError(
            "invalid_argument",
            "compose action must be one of %s" % sorted(ACTION_ENUM),
        )
    return action


def classify_action(action, has_image=False, pull=False, digest_approved=True):
    """Pure danger table (row 8 + task 07): down=dangerous; up-with-image=
    dangerous regardless of pull; up/build are dangerous whenever the
    resolved model digest differs from the last host-approved one;
    restart/logs are safe."""
    del pull  # orthogonal to the gate predicate by design (SS8.6 (c))
    if action == "down":
        return "dangerous"
    if action == "up" and has_image:
        return "dangerous"
    if action in ("up", "build") and not digest_approved:
        return "dangerous"
    return "safe"


def enforce_project_pin(project):
    """Row 10: the project value (when supplied) must equal the pin."""
    if project is not None and str(project) != PROJECT_PIN:
        raise ComposeScopeError(
            "scope_denied",
            "compose project is pinned to %r" % PROJECT_PIN,
        )
    return True


def validate_compose_file(compose_file, allowlist):
    """Row 11: basename allowlist only. '/' or '..' -> invalid_argument;
    unlisted basename -> scope_denied."""
    name = str(compose_file or "").strip()
    if not name or "/" in name or name == ".." or ".." in name.split(os.sep) or "\\" in name:
        raise ComposeScopeError(
            "invalid_argument",
            "compose_file must be a bare basename in %s" % sorted(allowlist),
        )
    if name not in set(allowlist or ()):
        raise ComposeScopeError(
            "scope_denied",
            "compose file %r is not allowlisted" % name,
        )
    return name


def validate_image_ref(image, allowed_repos):
    """MAJOR 10 fix: compose-layer image-ref validation. Runs
    UNCONDITIONALLY (executor-None mode included) BEFORE the override
    filename is built from the raw body string. Slashes in repo names stay
    legal (registry/repo:tag); the allowlist decides on the repo. The tag
    must be present and NOT case-insensitively 'latest'."""
    raw = image if isinstance(image, str) else str(image or "")
    name = raw.strip()
    if not name:
        raise ComposeScopeError(
            "image_not_allowed", "image must be a non-empty string",
        )
    if "\\" in name or "\x00" in name or ".." in name or re.search(r"\s", name):
        raise ComposeScopeError(
            "image_not_allowed",
            "image %r contains forbidden characters (backslash, newline, "
            "NUL, whitespace or '..')" % raw,
        )
    from .executor import _split_image  # reuse the registry-port-aware split
    repo, tag = _split_image(name)
    allowed = set(str(r) for r in (allowed_repos or ()))
    if repo not in allowed:
        raise ComposeScopeError(
            "image_not_allowed", "image repo %r is not allowlisted" % (repo,),
        )
    if not tag or tag.lower() == "latest":
        raise ComposeScopeError(
            "image_not_allowed",
            "image %r lacks an explicit immutable tag (bare/implicit :latest "
            "rejected)" % (name,),
        )
    return (repo, tag)


def parse_compose_networks(doc):
    """Extract service-level network names + network_mode forms from a
    compose mapping (dict-based; file loading stays OUT of this module)."""
    doc = doc if isinstance(doc, dict) else {}
    services = doc.get("services") or {}
    networks = set()
    network_modes = []
    top_level = doc.get("networks") or {}
    if isinstance(top_level, dict):
        networks.update(str(k) for k in top_level)
    for svc in (services or {}).values():
        if not isinstance(svc, dict):
            continue
        nets = svc.get("networks") or []
        if isinstance(nets, dict):
            networks.update(str(k) for k in nets)
        elif isinstance(nets, (list, tuple)):
            networks.update(str(n) for n in nets)
        mode = svc.get("network_mode")
        if mode:
            network_modes.append(str(mode))
    return {"networks": networks, "network_modes": network_modes}


def networks_within_operable(parsed, operable, action="build"):
    """Row 28 (SS8.11): parsed networks + network_mode must resolve WITHIN
    operable BEFORE the executor runs (applies to up/deploy too); any
    violation -> scope_denied pre-executor."""
    operable = set(str(n) for n in (operable or ()))
    for net in sorted(parsed.get("networks") or ()):
        if net not in operable:
            raise ComposeScopeError(
                "scope_denied",
                "compose network %r is outside the operable networks" % net,
            )
    for mode in parsed.get("network_modes") or []:
        lowered = str(mode).strip().lower()
        if lowered in ("host", "none") or lowered.startswith("container:"):
            raise ComposeScopeError(
                "scope_denied",
                "compose network_mode %r is outside the operable scope" % mode,
            )
    return True


def compose_cli_argv(action, compose_file, pinned_dir, extra_files=(), image=None,
                     pull=False, agent_project_dir=None, timeout_s=None, service=None):
    """The ONE compose argv shape (plan row 7): the `compose` subcommand
    FIRST (the API layer prepends only `docker`), --project-directory
    ALWAYS the pinned host path; compose files passed as basenames
    resolved UNDER the pinned dir (agent-supplied absolute paths are
    structurally ignored); `up` is DETACHED (-d)."""
    validate_action(action)
    del agent_project_dir  # never honored: the pin is a module constant
    # P3-fix blocker 1: "docker" is prepended by the API layer; the compose
    # plugin subcommand leads the args (plan row 7), and up runs DETACHED.
    argv = ["compose"]
    argv.extend([
        "--project-directory", str(pinned_dir),
        "-f", os.path.join(str(pinned_dir), str(compose_file)),
    ])
    for extra in extra_files or ():
        argv.extend(["-f", os.path.join(str(pinned_dir), str(extra))])
    argv.append(str(action))
    if action == "up":
        argv.append("-d")
        if pull:
            argv.append("--pull")
            # bool True and "always" both mean the policy pull (the API maps
            # body["pull"] through bool() before calling this builder).
            argv.append("always" if str(pull).lower() != "missing" else "missing")
        if service:
            # task 03: recreate ONE service of the pinned project
            argv.extend(["--no-deps", "--force-recreate", str(service)])
    elif service and action in ("restart", "logs", "build"):
        argv.append(str(service))
    return argv


# ===== task 07 (RV-03): resolved compose model validation =====
#
# The model is the dict `docker compose config --format json` prints (the
# production source, resolved through the executor seam), or the local parse
# normalized into that same shape (normalize_local_model; Api without an
# executor, i.e. tests). validate_compose_model() is the ONE reusable check
# (task 03's recreate/self-update must call it too).

# host paths that can never be bind-mounted, whatever bind_allow says
BIND_DENY_EXACT = ("/",)
BIND_DENY_PREFIXES = ("/etc", "/proc", "/sys", "/dev", "/boot", "/root",
                      "/var/lib/docker", "/var/run", "/run",
                      "/private/etc", "/private/var/run")
_ALLOWED_SECURITY_OPT = frozenset({"no-new-privileges", "no-new-privileges:true",
                                   "no-new-privileges=true"})
_DENY_IF_TRUTHY = ("privileged", "cap_add", "devices", "device_cgroup_rules",
                   "volumes_from", "ports")
_DENY_IF_SET = ("pid", "uts", "cgroup", "cgroup_parent", "userns_mode", "network_mode")
_ALLOWED_IPC = (None, "", "private", "shareable")


def _deny(service, key, message, code="scope_denied"):
    fields = {"key": key}
    if service is not None:
        fields["service"] = service
    raise ComposeScopeError(code, message, fields=fields)


def path_is_forbidden(path):
    """True for host paths no bind mount may ever expose (checked on both
    the normalized and the symlink-resolved form)."""
    for candidate in {os.path.normpath(str(path)), os.path.realpath(str(path))}:
        if os.path.basename(candidate) == "docker.sock":
            return True
        if candidate in BIND_DENY_EXACT:
            return True
        for prefix in BIND_DENY_PREFIXES:
            if candidate == prefix or candidate.startswith(prefix + "/"):
                return True
    return False


def resolve_bind_entry(entry, pinned_dir):
    entry = str(entry).strip()
    if os.path.isabs(entry):
        return os.path.normpath(entry)
    return os.path.normpath(os.path.join(str(pinned_dir or "/"), entry))


def _bind_allowed(source, bind_allow, pinned_dir):
    if not source or path_is_forbidden(source):
        return False
    real = os.path.realpath(str(source))
    for entry in bind_allow or ():
        base = os.path.realpath(resolve_bind_entry(entry, pinned_dir))
        if path_is_forbidden(base):
            continue
        if real == base or real.startswith(base.rstrip("/") + "/"):
            return True
    return False


def _normalize_volume(vol, pinned_dir):
    if isinstance(vol, dict):
        vol = dict(vol)
        if vol.get("type") == "bind" and vol.get("source"):
            vol["source"] = resolve_bind_entry(vol["source"], pinned_dir)
        return vol
    text = str(vol)
    parts = text.split(":")
    if len(parts) == 1:
        return {"type": "volume", "target": parts[0]}
    src, target = parts[0], parts[1]
    if src.startswith(("/", ".", "~")):
        return {"type": "bind", "source": resolve_bind_entry(src, pinned_dir), "target": target}
    return {"type": "volume", "source": src, "target": target}


def normalize_local_model(doc, pinned_dir):
    """Local parse -> the resolved-model shape. include/extends cannot be
    resolved locally: they are kept so the validator refuses them."""
    doc = doc if isinstance(doc, dict) else {}
    project = str(doc.get("name") or os.path.basename(str(pinned_dir or "").rstrip("/")) or "project")
    networks = {}
    for key, spec in (doc.get("networks") or {}).items():
        spec = spec if isinstance(spec, dict) else {}
        external = spec.get("external")
        name = spec.get("name")
        if isinstance(external, dict):  # legacy external: {name: x}
            name = external.get("name") or name
            external = True
        external = external is True
        networks[str(key)] = {"name": str(name or (key if external else "%s_%s" % (project, key))),
                              "external": external}
    services = {}
    for sname, svc in (doc.get("services") or {}).items():
        svc = dict(svc) if isinstance(svc, dict) else {}
        nets = svc.get("networks")
        if isinstance(nets, (list, tuple)):
            nets = {str(n): None for n in nets}
        if not nets and not svc.get("network_mode"):
            nets = {"default": None}
            networks.setdefault("default", {"name": "%s_default" % project, "external": False})
        if nets is not None:
            svc["networks"] = nets
        if svc.get("volumes") is not None:
            svc["volumes"] = [_normalize_volume(v, pinned_dir) for v in svc.get("volumes") or []]
        services[str(sname)] = svc
    model = {"name": project, "services": services, "networks": networks}
    for key in ("include", "volumes", "secrets", "configs"):
        if key in doc:
            model[key] = doc[key]
    return model


def validate_compose_model(model, *, operable, image_check=None, bind_allow=(), pinned_dir=None):
    """Refuse any service/top-level setting that escapes the operable scope or
    reaches the host. Raises ComposeScopeError(scope_denied |
    image_not_allowed, fields={"service", "key"})."""
    model = model if isinstance(model, dict) else {}
    operable = set(str(n) for n in (operable or ()))
    if model.get("include"):
        _deny(None, "include", "compose include: cannot be validated here; inline the services")
    networks = model.get("networks") or {}
    for vname, vspec in (model.get("volumes") or {}).items():
        vspec = vspec if isinstance(vspec, dict) else {}
        if vspec.get("driver_opts") or vspec.get("driver") not in (None, "", "local"):
            _deny(None, "volumes", "top-level volume %r uses a driver/driver_opts (host bind risk)" % vname)
    for kind in ("secrets", "configs"):
        for name, spec in (model.get(kind) or {}).items():
            spec = spec if isinstance(spec, dict) else {}
            src = spec.get("file")
            if src and not _bind_allowed(resolve_bind_entry(src, pinned_dir), bind_allow, pinned_dir):
                _deny(None, kind, "%s %r reads host file %r outside bind_allow" % (kind, name, src))
    for sname, svc in (model.get("services") or {}).items():
        svc = svc if isinstance(svc, dict) else {}
        if "extends" in svc:
            _deny(sname, "extends", "service %r uses extends:; inline it" % sname)
        for key in _DENY_IF_TRUTHY:
            if svc.get(key):
                _deny(sname, key, "service %r sets %s (host escalation)" % (sname, key))
        for key in _DENY_IF_SET:
            if svc.get(key) not in (None, ""):
                _deny(sname, key, "service %r sets %s=%r" % (sname, key, svc.get(key)))
        if svc.get("ipc") not in _ALLOWED_IPC:
            _deny(sname, "ipc", "service %r sets ipc=%r" % (sname, svc.get("ipc")))
        for opt in svc.get("security_opt") or []:
            if str(opt).strip() not in _ALLOWED_SECURITY_OPT:
                _deny(sname, "security_opt", "service %r security_opt %r not allowed" % (sname, opt))
        build = svc.get("build")
        if isinstance(build, dict) and any(build.get(k) for k in ("privileged", "network", "entitlements", "allow")):
            _deny(sname, "build", "service %r build sets privileged/network/entitlements" % sname)
        image = svc.get("image")
        if image and image_check is not None:
            try:
                image_check(str(image))
            except Exception as exc:
                _deny(sname, "image", "service %r image: %s" % (sname, exc), code="image_not_allowed")
        nets = svc.get("networks")
        if not nets:
            _deny(sname, "networks", "service %r joins no explicit operable network" % sname)
        for key in nets:
            spec = networks.get(str(key)) or {}
            name = spec.get("name") or key
            if spec.get("external") is not True or name not in operable:
                _deny(sname, "networks",
                      "service %r network %r must be external and one of %s" % (sname, key, sorted(operable)))
        for vol in svc.get("volumes") or []:
            vol = vol if isinstance(vol, dict) else _normalize_volume(vol, pinned_dir)
            vtype = vol.get("type") or "volume"
            if vtype == "bind":
                if not _bind_allowed(vol.get("source"), bind_allow, pinned_dir):
                    _deny(sname, "volumes",
                          "service %r bind source %r is outside [compose] bind_allow" % (sname, vol.get("source")))
            elif vtype not in ("volume", "tmpfs"):
                _deny(sname, "volumes", "service %r volume type %r not allowed" % (sname, vtype))
    return True


def model_digest(model):
    blob = json.dumps(model, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def model_summary(model):
    """{service: image or ''} - what the operator sees when approving."""
    return {str(k): str((v or {}).get("image") or "")
            for k, v in sorted(((model or {}).get("services") or {}).items())}
