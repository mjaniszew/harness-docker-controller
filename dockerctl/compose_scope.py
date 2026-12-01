"""Compose scoping (design SS8.4 + SS8.6 guardrails (c)/(d) + SS8.11):
pinned project, compose-file basename allowlist, action enum, the dangerous
classifier table, parsed-network validation BEFORE the executor, and the
compose argv builder that pins --project-directory. Stdlib only.

Error taxonomy: ComposeScopeError carries the API error code; api.py maps
it 1:1 (invalid_argument 400 / scope_denied 403).
"""

import os
import re
import shlex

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
    """Validation failure with the pinned API error code."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = str(code)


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


def classify_action(action, has_image=False, pull=False):
    """Pure danger table (row 8): down=dangerous; up-with-image=dangerous
    regardless of pull; build/up/restart/logs without image are not."""
    del pull  # orthogonal to the gate predicate by design (SS8.6 (c))
    if action == "down":
        return "dangerous"
    if action == "up" and has_image:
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
                     pull=False, agent_project_dir=None, timeout_s=None):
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
    return argv
