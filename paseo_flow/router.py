"""Select a configured Paseo profile and route an authorized task."""

from contextlib import ExitStack, nullcontext
import copy
from dataclasses import dataclass
from datetime import datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import sys
import time
from uuid import uuid4

from .discovery import NOTE_PREFIX, parse_notes

HERE = Path(__file__).resolve().parent
BUILTIN_ROLE_DIR = HERE / "roles"
CONFIG_DIR = None
ROLE_DIR = None
PASEO_CONFIG = None
TTL = 20 * 60
READERS = ("Reader", "Fallback Reader")
IMPLEMENTERS = ("Implementer", "Fallback Implementer")
ADVISORS = ("Advisor", "Fallback Advisor")
REVIEWER_ROLES = ("reviewer", "diff-review-agent")
DEFAULT_ROUTES = {
    **dict.fromkeys(("reader", "Explore"), READERS),
    **dict.fromkeys(("advisor", "plan-check-agent"), ADVISORS),
    **dict.fromkeys(REVIEWER_ROLES, ("Reviewer", "Fallback Reviewer")),
    **dict.fromkeys(("implementer", "implementation-agent"), IMPLEMENTERS),
    "fast-implementer": ("Fast Implementer", *IMPLEMENTERS),
    "small-implementer": ("Small Implementer", *IMPLEMENTERS),
    "complex-implementer": ("Complex Implementer", *IMPLEMENTERS),
}
REVIEWS = {"advisor", "plan-check-agent", "reviewer", "diff-review-agent"}
READER_ROLES = {role for role, route in DEFAULT_ROUTES.items() if route == READERS}
LEAF = "Execute this leaf task inline. Do not delegate or approve permission requests."
READ_ONLY = "Use read-only tools. Do not edit files, records, or settings."
DELEGATING_IMPLEMENTERS = frozenset({
    "implementer",
    "implementation-agent",
    "fast-implementer",
    "complex-implementer",
})
IMPLEMENTER_ROLES = DELEGATING_IMPLEMENTERS | {"small-implementer"}
HEADLINE_LIMIT = 120
IMPLEMENTER_REPORTING_POLICY = (
    "Implementer reporting policy: Work independently. Do not send routine progress updates, "
    "acknowledgements, or notices about failures you can resolve. Escalate only when you need a "
    "decision or authorization to proceed, or hit a blocker you cannot resolve; give concise "
    "evidence and a specific ask. Send one final handoff with the result, verification evidence, "
    "and remaining gaps. If coordinating others, follow up only when a new decision, requirement, "
    "correction, or actionable evidence changes what the child should do next; do not acknowledge "
    "or paraphrase. Explicit user instructions and required safety notifications take precedence."
)
SUBDELEGATION_ROLES = frozenset({"reader", "Explore", "small-implementer"})
LABEL_PREFIX = "paseo-flow-"
SCOPE = "paseo-flow-scope"
PROFILE = "paseo-flow-profile"
REQUEST = "paseo-flow-request"
LIVE = {"idle", "running", "initializing"}
ACTIVE_TURN_BEHAVIORS = ("steer", "queue")
DEFAULT_ACTIVE_TURN_BEHAVIOR = "steer"
UUID_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
HEX64_RE = re.compile(r"[0-9a-f]{64}")
SUBTASK_SUFFIX_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._-]{0,62}[A-Za-z0-9])?")


class Blocked(Exception):
    """Safe diagnostic that can go directly in the compact summary."""


class MutationExpired(Blocked):
    """The transport rejected the deadline before attempting any mutation."""


@dataclass(frozen=True)
class ResidentPolicy:
    roles: frozenset[str]
    scope_role: str
    profile_name: str
    normalize_task: object
    reject_non_resident_task: object
    find_candidate: object
    lock_name: object
    resume_check_op: str | None = None
    turn_prompt: object = None
    receipt_prompt: object = None
    session_id: object = None
    override_error: str = "resident tasks require the configured resident profile"
    missing_error: str = "resident unavailable; cannot substitute another profile"
    changed_error: str = "resident changed before delivery"
    resume_error: str = "cannot verify closed resident identity and persistence; reconcile before retrying"


@dataclass(frozen=True)
class Policy:
    routes: dict[str, tuple[str, ...]]
    reader_roles: frozenset[str]
    review_roles: frozenset[str]
    reviewer_roles: tuple[str, ...]
    delegating_implementers: frozenset[str]
    subdelegation_roles: frozenset[str]
    label_prefix: str = LABEL_PREFIX
    scope_label: str = SCOPE
    profile_label: str = PROFILE
    request_label: str = REQUEST
    note_prefix: str = NOTE_PREFIX
    title_prefix: str = "paseo-flow"
    diagnostic_commands: frozenset[str] = frozenset({"doctor", "attach"})
    routes_path_fn: object = None
    config_stamp_fn: object = None
    role_prompt_fn: object = None
    role_prompt_path_fn: object = None
    turn_guard_fn: object = None
    extra_cli_flags_fn: object = None
    transport_loader: object = None
    ops_runner: object = None
    syncable_fn: object = None
    resident: ResidentPolicy | None = None
    resident_doctor: object = None
    legacy_tier_scope: str | None = None
    split_guard_fn: object = None
    turn_bound_roles: frozenset[str] = frozenset()
    lookup_scope_fn: object = None
    delegated_mcp: tuple[str, str] | None = None


DEFAULT_POLICY = Policy(
    routes=DEFAULT_ROUTES,
    reader_roles=frozenset(READER_ROLES),
    review_roles=frozenset(REVIEWS),
    reviewer_roles=REVIEWER_ROLES,
    delegating_implementers=DELEGATING_IMPLEMENTERS,
    subdelegation_roles=SUBDELEGATION_ROLES,
)


def config_dir():
    return CONFIG_DIR if CONFIG_DIR is not None else Path.home() / ".config" / "paseo-flow"


def paseo_config():
    home = os.getenv("PASEO_HOME")
    if home:
        return Path(home).expanduser() / "config.json"
    return PASEO_CONFIG if PASEO_CONFIG is not None else Path.home() / ".paseo" / "config.json"


def add_commands(commands, *, policy=None):
    from . import collab

    p = policy or DEFAULT_POLICY
    collab.add_command(commands, lookups=p.lookup_scope_fn is not None)
    for command in ("select-profile", "dispatch", "recover"):
        cli = commands.add_parser(command, allow_abbrev=False)
        cli.add_argument("role", choices=sorted(p.routes))
        cli.add_argument("--session", help="stable session ID (defaults to PASEO_AGENT_ID)")
        if p.extra_cli_flags_fn is not None:
            p.extra_cli_flags_fn(cli, command)
        cli.add_argument("--refresh", action="store_true")
        cli.add_argument("--dry-run", action="store_true")
        cli.add_argument("--workspace", required=command != "select-profile")
        cli.add_argument(
            "--task",
            required=command != "select-profile",
            help="stable work item or reader domain",
        )
        cli.add_argument(
            "--quota-failed",
            metavar="PROFILE",
            help="prior confirmed quota failure, continue after this profile",
        )
        if command != "select-profile":
            if p.turn_bound_roles:
                cli.add_argument("--grant", help="current turn grant for " + ", ".join(sorted(p.turn_bound_roles)))
            cli.add_argument(
                "--behavior",
                choices=ACTIVE_TURN_BEHAVIORS,
                help="active-turn behavior (new dispatches default to steer; retries keep the original)",
            )
            cli.add_argument(
                "--prepare-notify",
                action="store_true",
                help="preview only: plan a durable subscription dispatch",
            )
            cli.add_argument(
                "--await-notify",
                action="store_true",
                help="create an empty child if needed and send only after durable subscription",
            )
            cli.add_argument("--frame", help="review frame identity including its revision")
            cli.add_argument("--delta", type=int, help="positive review round for the same frame")
            cli.add_argument("--prompt-file", type=Path, help="read UTF-8 file instead of stdin")
            cli.add_argument(
                "--full-prompt-file",
                type=Path,
                help="full scope for a cold delta fallback",
            )
            cli.add_argument(
                "--confirmed-not-sent",
                action="store_true",
                help="clear an uncertain attempt only after checking Paseo",
            )
            if command == "recover":
                cli.add_argument(
                    "--cancel-subscription",
                    metavar="CHILD_ID",
                    help="clear a verified unsent pending subscription marker for this child",
                )


def digest(*parts):
    return hashlib.sha256(json.dumps(parts, separators=(",", ":")).encode()).hexdigest()


def load_json(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default


def _open_routing_file(path, mode, *, encoding=None):
    return open(path, mode, encoding=encoding, opener=lambda name, flags: os.open(name, flags, 0o600))


def route_override(role, *, policy=None):
    p = policy or DEFAULT_POLICY
    path = p.routes_path_fn() if p.routes_path_fn is not None else config_dir() / "routes.json"
    config = load_json(path, {})
    if not isinstance(config, dict) or set(config) - p.routes.keys():
        raise Blocked("invalid routes.json")
    for names in config.values():
        if (
            not isinstance(names, list)
            or not names
            or any(not isinstance(name, str) or not name.strip() for name in names)
            or len(set(names)) != len(names)
        ):
            raise Blocked("routes.json requires ordered, unique, nonempty profile names")
    return config.get(role)


def routes_for(role, profiles, override=None, *, policy=None):
    p = policy or DEFAULT_POLICY
    resident = p.resident
    if resident is not None and role in resident.roles:
        if override is not None and tuple(override) != p.routes[role]:
            raise Blocked(resident.override_error)
        return p.routes[role]
    if override is not None:
        return tuple(override)
    builtins = p.routes[role]
    additions = {}
    for profile in profiles:
        name = profile["name"]
        if name in builtins:
            continue
        fields = parse_notes(profile, prefix=p.note_prefix)
        if fields is None:
            continue
        target = fields.get("role")
        matches = (
            p.routes.get(target) == builtins
            if target is not None
            else any(
                name.startswith(tier + " - ") and name[len(tier) + 3:].strip()
                for tier in builtins
            )
        )
        if matches:
            additions[name] = int(fields.get("priority", 100))
    ordered = sorted(additions, key=additions.get)
    return (
        *[name for name in ordered if additions[name] < 100],
        *builtins,
        *[name for name in ordered if additions[name] >= 100],
    )


def retired_before(names, failed):
    if not failed:
        return set()
    if failed not in names:
        raise Blocked("--quota-failed requires a routed profile")
    return set(names[: names.index(failed) + 1])


def _file_stamp(path):
    try:
        info = path.stat()
    except FileNotFoundError:
        return None
    return [info.st_mtime_ns, info.st_size]


def config_stamp():
    return [_file_stamp(paseo_config()), _file_stamp(config_dir() / "usage-sources.json")]


def role_prompt_path(role):
    if role not in DEFAULT_ROUTES:
        return None
    user_dir = ROLE_DIR if ROLE_DIR is not None else config_dir() / "roles"
    candidate = user_dir / f"{role}.md"
    if candidate.is_file() or candidate.is_symlink():
        return candidate
    bundled = BUILTIN_ROLE_DIR / f"{role}.md"
    if bundled.is_file():
        return bundled
    return None


def _read_role_prompt_file(path):
    if path is None:
        return None
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        raise Blocked("role prompt unavailable") from None
    if text.startswith("---\n"):
        front, end, body = text.removeprefix("---\n").partition("\n---\n")
        if not (front and end and body.strip()):
            raise Blocked("invalid role prompt")
        return body.strip()
    if not text.strip():
        raise Blocked("invalid role prompt")
    return text.strip()


def role_prompt(role):
    return _read_role_prompt_file(role_prompt_path(role))


def quota(profile, usage, now):
    """Return eligibility and whether a cached report needs refreshing."""
    refs = profile["usageReportIds"]
    tight = False
    eligible = True
    for ref in refs:
        report = usage.get(ref, {})
        windows = report.get("windows") or []
        # Antigravity reports Gemini and third-party windows on the same account.
        if profile["provider"] == "antigravity":
            model = profile["model"].split("/")[-1].lower()
            prefix = "gemini-" if model.startswith("gemini-") else "3p-"
            windows = [w for w in windows if str(w.get("id", "")).startswith(prefix)]
        windows = [
            w
            for w in windows
            if w.get("enabled") is not False
            and "disabled" not in str(w.get("label", "")).lower()
        ]
        stale = report.get("stale") is not False
        fetched = report.get("fetchedAt")
        if fetched:
            fetched_at = datetime.fromisoformat(fetched.replace("Z", "+00:00"))
            stale |= fetched_at.tzinfo is None or not -60 <= now - fetched_at.timestamp() < TTL
        tight |= stale
        eligible &= report.get("status") == "available" and not stale and bool(windows)
        for window in windows:
            used, remaining = window.get("usedPct"), window.get("remainingPct")
            if type(used) not in (int, float) and type(remaining) in (int, float):
                used = 100 - remaining
            if not (type(used) in (int, float) and 0 <= used <= 100):
                eligible = False
                continue
            tight |= used >= 75
            eligible &= used < 100
            if remaining is not None:
                eligible &= type(remaining) in (int, float) and 0 < remaining <= 100
            reset = window.get("resetsAt")
            if reset:
                reset_at = datetime.fromisoformat(reset.replace("Z", "+00:00"))
                if reset_at.tzinfo is None or reset_at.timestamp() <= now:
                    tight, eligible = True, False
    return eligible, tight


def selection(snapshot, names, now, *, policy=None):
    p = policy or DEFAULT_POLICY
    profiles = {}
    reasons = {}
    for profile in snapshot["profiles"]:
        name = profile["name"]
        if name not in names:
            continue
        if name in profiles:
            raise Blocked("ambiguous configured profile name")
        profiles[name] = profile
    for name in names:
        profile = profiles.get(name)
        if not profile:
            reasons[name] = "missing"
            continue
        directive = parse_notes(profile, prefix=p.note_prefix)
        if directive is None or ("role" in directive and directive["role"] not in p.routes):
            reasons[name] = "invalid-routing-notes"
            continue
        if (
            profile.get("available") is not True
            or profile["provider"] in snapshot.get("unavailableProviders", [])
        ):
            reasons[name] = (
                "missing-usage-binding"
                if profile.get("blockedReason") == "unconfigured usage source"
                else "unavailable"
            )
            continue
        eligible, tight = quota(profile, snapshot["usage"], now)
        if tight:
            yield "refresh", None
        if not eligible:
            reasons[name] = "quota"
            continue
        yield "selected", profile
        return
    yield "blocked", reasons


def read_prompt(path):
    if path is None and sys.stdin.isatty():
        raise Blocked("provide --prompt-file or pipe a prompt on stdin")
    with path.open(encoding="utf-8") if path else nullcontext(sys.stdin) as stream:
        value = stream.read(256_001)
    return _validate_prompt(value)


def _validate_prompt(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 256_000 or "\x00" in value:
        raise Blocked("expected a nonempty UTF-8 prompt of at most 256000 characters")
    try:
        value.encode("utf-8")
    except UnicodeError:
        raise Blocked("expected a nonempty UTF-8 prompt of at most 256000 characters") from None
    return value


def _scoped_labels(labels, prefix=LABEL_PREFIX):
    if not isinstance(labels, dict):
        raise Blocked("agent labels unavailable")
    out = {}
    for k, v in labels.items():
        if isinstance(k, str) and k.startswith(prefix):
            if not isinstance(v, str) or not v:
                raise Blocked(f"invalid {prefix.rstrip('-')} label")
            out[k] = v
    return out


def _paseo_flow_labels(labels):
    return _scoped_labels(labels, LABEL_PREFIX)


def _cancelled_ids(frame):
    if not isinstance(frame, dict):
        raise Blocked("invalid routing state")
    if "cancelled" not in frame:
        return set()
    raw = frame["cancelled"]
    if not isinstance(raw, list) or any(not isinstance(item, str) or not item.strip() for item in raw):
        raise Blocked("invalid routing state")
    return set(raw)


def subtask_prefix(workspace, parent_task, caller):
    tag = digest(workspace, parent_task, caller)[:12]
    return f"{parent_task}/sub/{tag}/"


def valid_subtask(task, prefix):
    if not isinstance(task, str) or not task.startswith(prefix):
        return False
    suffix = task.removeprefix(prefix)
    return bool(SUBTASK_SUFFIX_RE.fullmatch(suffix)) and ".." not in suffix


def turn_guard(role, review, *, workspace=None, task=None, caller=None, delegated=False,
               delegable=True, policy=None):
    p = policy or DEFAULT_POLICY
    if role in p.delegating_implementers and not delegated and delegable:
        ws = shlex.quote(workspace) if workspace else "<workspace>"
        prefix = (
            subtask_prefix(workspace, task, caller)
            if workspace and task and caller
            else (f"{task}/sub/<assigned-tag>/" if task else "<parent-task>/sub/<assigned-tag>/")
        )
        display_prefix = json.dumps(prefix) if any(ch in prefix for ch in "\r\n") else prefix
        example_task = shlex.quote(f"{prefix}<slug>")
        agent_note = (
            f"Use your own UUID ({caller}) as --session if PASEO_AGENT_ID is unset"
            if caller
            else "Use your own agent UUID as --session if PASEO_AGENT_ID is unset"
        )
        cli_name = p.title_prefix
        if p.subdelegation_roles == SUBDELEGATION_ROLES:
            sub_list = "reader, Explore, small-implementer"
            sub_pipe = "reader|Explore|small-implementer"
        else:
            ordered = sorted(p.subdelegation_roles)
            sub_list = ", ".join(ordered)
            sub_pipe = "|".join(ordered)
        return (
            "You are a first-tier implementer. Do not approve permission requests.\n"
            f"Bounded two-level delegation (only after actual {cli_name} delivery, never from a preview or manual creation):\n"
            f"- Workspace (same workspace only): {ws}\n"
            f"- Task key prefix: {display_prefix} (append a slug matching [A-Za-z0-9][A-Za-z0-9._-]{{0,62}}[A-Za-z0-9], no '..', '/', ':' or spaces; reuse the same key on follow-ups)\n"
            f"- Allowed sub-roles: {sub_list} only (all sub-workers and all small-implementers are leaves; max 2 levels)\n"
            f"- Dispatch: {cli_name} dispatch <{sub_pipe}> --workspace {ws} --task {example_task} --prompt-file <brief.md> --await-notify\n"
            f"- Recover: {cli_name} recover <{sub_pipe}> --workspace {ws} --task {example_task} --prompt-file <original-brief.md>\n"
            f"- Caller identity: {agent_note}; never substitute the root coordinator UUID.\n"
            "- Limits: assign disjoint files (brief constraint, not an OS sandbox); on action=subscribe call subscribe_agent for the returned agent ID and repeat the identical command; wait for results and verify before reporting. Only the root coordinator may request independent reviews (including cross-repo reviews). Return unresolved or blocked work to the coordinator."
        )
    guard = LEAF
    if role in p.reader_roles:
        guard += " " + READ_ONLY + " Return at most 8 lines with evidence anchors and gaps."
    elif review:
        guard += " " + READ_ONLY
    return guard


_PARAGRAPH_SPLIT = re.compile(r"(?:\r?\n){2}")
_STRUCTURAL_HEADLINE = re.compile(
    r"^(?:[`~<>#|=]|[-*_](?:\s*[-*_]){2,}\s*$|[-+*](?:\s|$)|\d+[.)](?:\s|$))"
    r"|`{3,}|~{3,}|<!--|<\?[A-Za-z_]|<!(?:[A-Za-z]|\[CDATA\[)"
    r"|(?i:</?(?:script|style|pre|textarea|title|iframe|frameset|frame|object|embed|"
    r"svg|math|noscript|template|xmp|plaintext|listing|blockquote|details|div|"
    r"html|head|body|meta|link|base|form|input|button|img|audio|video|source|"
    r"track|canvas|portal)(?=$|[\s/>]))"
    r"|(?i:<[A-Za-z][A-Za-z0-9-]*(?:\s+|/)(?:on[a-z]+|href|src|srcdoc|style|formaction|xlink:href)\s*=)"
    r"|<[A-Za-z][A-Za-z0-9-]*\s+[A-Za-z_:][A-Za-z0-9_.:-]*\s*=\s*(?:\"[^\"]*\"|'[^']*'|[^\s<>]+)[^<>]*>"
)
_EXPLICIT_PROJECT = re.compile(r"(?:\w|@\w)[\w .+\-#/／&()'’]*")


def _inert_preview(headline):
    cleaned = re.sub(r"<!--", " ", headline)
    cleaned = re.sub(r"[^\w .,!?…'’()／/，。！？、+-]+", " ", cleaned)
    cleaned = re.sub(r"^(?:\d+[.)]\s*|[-+]\s*)+", "", cleaned)
    cleaned = " ".join(cleaned.split()).strip(" -+.,!?")
    preview = f"Structured brief: {cleaned}" if cleaned else "Structured brief"
    return preview if len(preview) <= HEADLINE_LIMIT else preview[:HEADLINE_LIMIT - 1] + "…"


def after_leading_rule(text, rule):
    if not rule:
        return text
    rest = text.removeprefix(rule)
    if rest == text:
        return text
    if rest in ("", "\n", "\r\n"):
        return ""
    match = _PARAGRAPH_SPLIT.match(rest)
    if match is not None:
        return rest[match.end():]
    return text


def unmanaged_profile_prompt(text, static):
    managed = set(static.replace("\r\n", "\n").split("\n\n")) | {IMPLEMENTER_REPORTING_POLICY}
    managed.discard("")
    while True:
        match = _PARAGRAPH_SPLIT.search(text)
        if match is None:
            if text.removesuffix("\r\n").removesuffix("\n").replace("\r\n", "\n") in managed:
                return ""
            break
        paragraph = text[:match.start()]
        if paragraph.replace("\r\n", "\n") not in managed:
            break
        next_text = text[match.end():]
        if len(next_text) >= len(text):
            break
        text = next_text

    # Older profiles may end with the reporting paragraph after plain prose.
    prose, separator, last = text.rpartition("\n\n")
    if separator and last.rstrip("\r\n") == IMPLEMENTER_REPORTING_POLICY and all(
        re.fullmatch(r"\w[\w .,!?…’'()/，。！？、-]*", line)
        and not re.match(r"\d+[.)](?:\s|$)", line)
        for line in prose.splitlines() if line
    ):
        return prose
    return text


def top_level_rules(static):
    # The adapter declares rules as trusted text. Leave ambiguous formatting in the turn.
    return not re.search(
        r"<!--|(?m:^[ ]{4}|^[ \t]*\t|^[ \t]*(?:(?:[-+*]|\d+[.)])\s+)*(?:`{3,}|~{3,}|[<>]))",
        static,
    )


def fixed_rules_installed(system, static):
    return top_level_rules(static) and (
        not static or system == static or system.startswith(static + "\n\n")
    )


def guard_parts(role, review, *, workspace=None, task=None, caller=None, delegated=False,
                delegable=False, policy=None, for_launch=False):
    p = policy or DEFAULT_POLICY
    context = dict(workspace=workspace, task=task, caller=caller,
                   delegated=delegated, delegable=delegable)
    reporting = IMPLEMENTER_REPORTING_POLICY if role in IMPLEMENTER_ROLES | p.delegating_implementers else ""
    if p.split_guard_fn is not None:
        parts = p.split_guard_fn(role, review, **context)
        if (
            not isinstance(parts, tuple) or len(parts) != 2
            or not all(isinstance(part, str) for part in parts)
        ):
            raise Blocked("invalid split guard")
        static, dynamic = parts
    elif p.turn_guard_fn is not None:
        static = "Do not approve permission requests."
        dynamic = "" if for_launch else p.turn_guard_fn(role, review, **context)
    else:
        static, dynamic = LEAF, ""
        if role in p.delegating_implementers:
            static = (
                "Do not approve permission requests. Execute inline unless the current delivered "
                "brief explicitly authorizes bounded delegation for this turn. Prior briefs and "
                "previews do not grant authorization. Only first-level implementers may delegate.\n\n"
                "When authorized, assign disjoint files. All helpers are leaves. Use only the "
                "authorized workspace, role and task prefix with a stable slug matching "
                "[A-Za-z0-9][A-Za-z0-9._-]{0,62}[A-Za-z0-9] and no '..'. "
                f"Use {p.title_prefix} dispatch <role> --workspace <workspace> --task <prefixed-key> "
                "--prompt-file <brief.md> --await-notify. On action=subscribe, subscribe to the "
                "returned agent ID and repeat the identical command. Recover verified unsent "
                f"work with {p.title_prefix} recover and the original role, workspace, task and brief. "
                "Use your own UUID as --session if PASEO_AGENT_ID is unset. Wait for results "
                "and verify before reporting. Only the root coordinator may request independent "
                "reviews. Return unresolved or blocked work to the coordinator."
            )
            if not delegated and delegable and workspace and task and caller:
                prefix = subtask_prefix(workspace, task, caller)
                display_prefix = json.dumps(prefix) if any(ch in prefix for ch in "\r\n") else prefix
                roles = ("reader, Explore, small-implementer" if p.subdelegation_roles == SUBDELEGATION_ROLES
                         else ", ".join(sorted(p.subdelegation_roles)))
                dynamic = (
                    "Bounded two-level delegation authorized for this turn only.\n"
                    f"- Workspace (same workspace only): {shlex.quote(workspace)}\n"
                    f"- Task key prefix: {display_prefix}\n"
                    f"- Allowed sub-roles: {roles} only\n"
                    f"- Caller UUID: {caller}"
                )
            else:
                dynamic = LEAF
        if role in p.reader_roles:
            static += "\n\n" + READ_ONLY + "\n\nReturn at most 8 lines with evidence anchors and gaps."
        elif review:
            static += "\n\n" + READ_ONLY
    static = unmanaged_profile_prompt(static, "").strip("\r\n")
    if reporting:
        static = "\n\n".join(filter(None, (reporting, static)))
    return static, dynamic


def split_headline(prompt):
    lines = prompt.splitlines(keepends=True)
    index, first = next((i, line) for i, line in enumerate(lines) if line.strip())
    headline = first.strip()
    body = prompt
    if _STRUCTURAL_HEADLINE.search(headline):
        headline = _inert_preview(headline)
    elif len(headline) > HEADLINE_LIMIT:
        headline = headline[:HEADLINE_LIMIT - 1] + "…"
    elif first.rstrip() == headline:
        remaining = "".join(lines[index + 1:])
        project, separator, action = headline.partition("｜")
        explicit_headline = separator and _EXPLICIT_PROJECT.fullmatch(project) and action.strip()
        plain_headline = (
            re.fullmatch(r"\w[\w .,!?…'’()／/，。！？、-]*", headline)
            and not re.match(r"\d+[.)]\s", headline)
        )
        # Keep structured briefs intact unless they begin with a standalone title.
        standalone = (
            not remaining.strip()
            or (plain_headline and not lines[index + 1].strip())
        )
        if explicit_headline:
            body = remaining
        elif standalone:
            body = remaining.lstrip("\r\n")

    return headline, body


def build_brief(args, review, prompt, full_prompt, is_create, *, agent=None, delegated=False,
                delegable=True, policy=None, guards=None, static_at_launch=False):
    p = policy or DEFAULT_POLICY
    if is_create and review and args.delta is not None:
        if full_prompt is None:
            raise Blocked("fresh review requires --full-prompt-file")
        prompt = full_prompt
    static, dynamic = guards if guards is not None else guard_parts(
        args.role, review, workspace=args.workspace, task=args.task, caller=agent,
        delegated=delegated, delegable=delegable, policy=p,
    )
    resident = p.resident is not None and args.role in p.resident.roles
    turn_text = None
    if resident and p.resident.turn_prompt is not None:
        turn_text, _ = p.resident.turn_prompt(args.role)

    reporting = ""
    if args.role in IMPLEMENTER_ROLES | p.delegating_implementers:
        reporting = IMPLEMENTER_REPORTING_POLICY
        static = after_leading_rule(static, reporting)
        # Accept only the old exact reporting prefix, before any task content.
        legacy_body = after_leading_rule(prompt, reporting)
        if legacy_body.strip():
            prompt = legacy_body

    headline, body = split_headline(prompt)
    return "\n\n".join(filter(None, (
        headline, dynamic, None if static_at_launch else static, turn_text,
        None if static_at_launch else reporting, body,
    )))


def launch_settings(profile, override, *, static=None):
    settings = {}
    mode = profile.get("modeId")
    if mode is not None:
        if not isinstance(mode, str) or not mode.strip():
            raise Blocked("invalid profile modeId")
        settings["modeId"] = mode
    if profile.get("thinkingOptionId"):
        settings["thinkingOptionId"] = profile["thinkingOptionId"]
    if profile.get("options"):
        settings["features"] = profile["options"]
    profile_prompt = profile.get("systemPrompt")
    if static is None:
        system = override if override is not None else profile_prompt
    else:
        if profile_prompt is not None and not isinstance(profile_prompt, str):
            raise Blocked("invalid profile systemPrompt")
        prefix = static
        if not top_level_rules(prefix):
            reporting = IMPLEMENTER_REPORTING_POLICY
            prefix = reporting if after_leading_rule(static, reporting) != static else ""
        profile_text = unmanaged_profile_prompt(profile_prompt or "", prefix)
        sources = dict.fromkeys(filter(None, (profile_text, override)))
        system = "\n\n".join(filter(None, (prefix, *sources)))
    if system:
        settings["systemPrompt"] = system
    return settings


class Router:
    def __init__(self, call, state, persist, now=None, *, require_delegated=False, policy=None,
                 doctor_alternates=()):
        self.call = call
        self.state = state
        self.persist = persist
        self.now = time.time() if now is None else now
        self.current_time = time.time if now is None else lambda: self.now
        self._delegated = None
        self._caller_workspace = None
        self._require_delegated = require_delegated
        self.policy = policy or DEFAULT_POLICY
        self.doctor_alternates = doctor_alternates

    def _stamp(self):
        fn = self.policy.config_stamp_fn
        return fn() if fn is not None else config_stamp()

    def _role_prompt(self, role):
        fn = self.policy.role_prompt_fn
        if fn is not None:
            return fn(role)
        path_fn = self.policy.role_prompt_path_fn
        if path_fn is not None:
            return _read_role_prompt_file(path_fn(role))
        return role_prompt(role)

    def _role_prompt_path(self, role):
        fn = self.policy.role_prompt_path_fn
        if fn is not None:
            return fn(role)
        if self.policy.role_prompt_fn is not None:
            return None
        return role_prompt_path(role)

    def profile(self, args, explicit, retired):
        p = self.policy
        cache = self.session_state.get("profiles", {})
        age = self.now - cache.get("at", 0)
        stamp = self._stamp()
        refreshed = (
            args.refresh
            or args.quota_failed
            or not 0 <= age < TTL
            or "snapshot" not in cache
            or "config" not in cache
            or cache["config"] != stamp
            or any("notes" not in item for item in cache["snapshot"]["profiles"])
        )
        if refreshed:
            cache = self.refresh()
        while True:
            snapshot = cache["snapshot"]
            names = routes_for(args.role, snapshot["profiles"], explicit, policy=p)
            skipped = retired | retired_before(names, args.quota_failed)
            candidates = [name for name in names if name not in skipped]
            if not candidates:
                raise Blocked("no remaining configured profile")
            for result, value in selection(snapshot, candidates, self.now, policy=p):
                if result == "refresh" and not refreshed:
                    cache, refreshed = self.refresh(), True
                    break
                if result == "selected":
                    return value, names, skipped
                if result == "blocked":
                    codes = ",".join(f"{name}={reason}" for name, reason in value.items())
                    raise Blocked(f"no eligible configured profile ({codes})")

    def refresh(self):
        p = self.policy
        self.session_state.pop("profiles", None)
        self.persist()
        stamp = self._stamp()
        result = self.call("list_profiles")
        # Preserve routing directives without copying the rest of the UI notes to disk.
        fields = {
            "name",
            "provider",
            "model",
            "modeId",
            "thinkingOptionId",
            "systemPrompt",
            "options",
            "usageReportIds",
            "available",
            "blockedReason",
        }
        profiles = []
        for profile in result["profiles"]:
            routing = parse_notes(profile, prefix=p.note_prefix)
            # Keep invalid directives invalid when the cached route is evaluated.
            notes = (
                p.note_prefix + " " + " ".join(f"{k}={v}" for k, v in routing.items())
                if routing
                else (p.note_prefix if routing is None else "")
            )
            profiles.append({**{k: v for k, v in profile.items() if k in fields}, "notes": notes})
        cached = {
            "at": self.now,
            "config": stamp,
            "snapshot": {
                "profiles": profiles,
                "usage": {
                    k: {key: v.get(key) for key in ("windows", "status", "stale", "fetchedAt")}
                    for k, v in result["usage"].items()
                },
                "unavailableProviders": result.get("unavailableProviders", []),
            },
        }
        self.session_state["profiles"] = cached
        self.persist()
        return cached

    def agents(self, workspace):
        result = self.call("list_agents", workspaceId=workspace)
        if result.get("hasMore"):
            raise Blocked("agent inventory incomplete")
        if workspace is None:
            return result["agents"]
        return [agent for agent in result["agents"] if agent.get("workspaceId") == workspace]

    def verify_child_parent(self, agent_id, caller, workspace, expected_labels=None, *, resume=False,
                            include_row=False):
        p = self.policy
        if not isinstance(agent_id, str) or not agent_id:
            raise Blocked(
                "created agent identity could not be verified; reconcile in Paseo before retrying"
            )
        matches = [agent for agent in self.agents(workspace) if agent.get("agentId") == agent_id]
        if len(matches) != 1:
            raise Blocked(
                "created agent unavailable in requested workspace; reconcile in Paseo before retrying"
            )
        row = matches[0]
        if expected_labels:
            row_labels = row.get("labels", {})
            if not isinstance(row_labels, dict) or any(
                row_labels.get(k) != v for k, v in expected_labels.items()
            ):
                raise Blocked(
                    "worker labels do not match this dispatch; reconcile in Paseo before retrying"
                )
            if p.request_label in expected_labels and (
                _scoped_labels(row_labels, p.label_prefix) != expected_labels
            ):
                raise Blocked(
                    "worker labels do not match this dispatch; reconcile in Paseo before retrying"
                )
        allowed = {"closed"} if resume else LIVE
        row_status = str(row.get("status") or "").lower()
        if expected_labels and (row.get("archivedAt") or row_status not in allowed):
            raise Blocked("created agent is not live; reconcile in Paseo before retrying")
        if row.get("parentAgentId") is not None and row.get("parentAgentId") != caller:
            raise Blocked("created agent parent mismatch; reconcile in Paseo before retrying")
        snapshot = self.call("get_agent_status", agentId=agent_id)
        snap = snapshot.get("snapshot") if isinstance(snapshot, dict) else None
        snap_status = str((snapshot or {}).get("status") or "").lower()
        if not isinstance(snap, dict) or snap.get("id") != agent_id:
            raise Blocked(
                "created agent identity could not be verified; reconcile in Paseo before retrying"
            )
        if expected_labels and (snap.get("archived") or snap_status not in allowed):
            raise Blocked("created agent is not live; reconcile in Paseo before retrying")
        if snap.get("workspaceId") is not None and snap.get("workspaceId") != workspace:
            raise Blocked("created agent workspace mismatch; reconcile in Paseo before retrying")
        if snap.get("parentAgentId") != caller:
            raise Blocked("created agent parent mismatch; reconcile in Paseo before retrying")
        if resume:
            resident = p.resident
            if (
                resident is None
                or not resident.resume_check_op
                or not expected_labels
                or expected_labels.get(p.profile_label) != resident.profile_name
                or self.call(
                    resident.resume_check_op,
                    agentId=agent_id,
                    caller=caller,
                    workspace=workspace,
                    labels=expected_labels,
                )
                is not True
            ):
                raise Blocked(
                    resident.resume_error
                    if resident is not None
                    else "cannot verify closed agent identity and persistence; reconcile before retrying"
                )
        return (snap, row) if include_row else snap

    def verify_workspace(self, workspace, parent_ws, source):
        if not isinstance(workspace, str) or not workspace.strip():
            raise Blocked("target workspace unavailable")
        result = self.call("list_workspaces", includeBackground=True)
        rows = result.get("workspaces") if isinstance(result, dict) else None
        if not isinstance(rows, list) or result.get("hasMore") or not all(
            isinstance(row, dict) for row in rows
        ):
            raise Blocked("workspace inventory incomplete")

        def pick(ws_id, message, *, allow_background=False):
            matches = [row for row in rows if row.get("workspaceId") == ws_id]
            if len(matches) != 1:
                raise Blocked(message)
            row = matches[0]
            if (
                row.get("archivedAt")
                or row.get("archived") is True
                or (not allow_background and row.get("background") is True)
                or not isinstance(row.get("cwd"), str)
                or not row["cwd"].strip()
            ):
                raise Blocked(message)
            return row

        pick(parent_ws, f"{source} agent workspace unavailable", allow_background=True)
        return pick(workspace, "target workspace unavailable")

    def _allow_cross_workspace(self, args):
        p = self.policy
        role = getattr(args, "role", None)
        return getattr(args, "command", None) in {"dispatch", "recover"} and (
            role in p.reviewer_roles
            or (role in p.routes and (role in p.delegating_implementers or role == "small-implementer"))
        )

    def _managed_ids(self):
        managed = self._managed_ids_in(self.state)
        for state in self.doctor_alternates:
            managed.update(self._managed_ids_in(state))
        return managed

    @staticmethod
    def _managed_ids_in(state):
        workers = state.get("workers", ())
        if not isinstance(workers, (list, tuple, set)):
            raise Blocked("invalid routing state")
        records = state.get("dispatchRecords", {})
        if not isinstance(records, dict):
            raise Blocked("invalid routing state")
        tasks = state.get("tasks", {})
        if not isinstance(tasks, dict):
            raise Blocked("invalid routing state")
        managed = set(workers) | set(records)
        for tdata in tasks.values():
            if not isinstance(tdata, dict):
                raise Blocked("invalid routing state")
            pending = tdata.get("pending")
            if pending is not None:
                if not isinstance(pending, dict):
                    raise Blocked("invalid routing state")
                if isinstance(pending.get("agent"), str):
                    managed.add(pending["agent"])
                choice = pending.get("choice")
                if isinstance(choice, dict) and isinstance(choice.get("agent"), str):
                    managed.add(choice["agent"])
            frames = tdata.get("frames", {})
            if not isinstance(frames, dict):
                raise Blocked("invalid routing state")
            for fdata in frames.values():
                if not isinstance(fdata, dict):
                    raise Blocked("invalid routing state")
                completed = fdata.get("completed", {})
                if not isinstance(completed, dict):
                    raise Blocked("invalid routing state")
                for entry in completed.values():
                    if isinstance(entry, dict) and isinstance(entry.get("agent"), str):
                        managed.add(entry["agent"])
        return managed

    def _check_delegating_record(self, agent_id, *, expected=None, allow_pending_task=None,
                                 caller_row=None):
        p = self.policy
        records = self.state.get("dispatchRecords")
        if not isinstance(records, dict) or agent_id not in records:
            raise Blocked("a dispatch-managed leaf cannot delegate")
        record = records[agent_id]
        if not isinstance(record, dict) or record.get("ambiguous"):
            raise Blocked("delegating caller state is ambiguous; cannot delegate")
        role = record.get("role")
        rec_ws = record.get("workspace")
        root = record.get("root")
        parent_task = record.get("task")
        task_key = record.get("taskKey")
        owner_session = record.get("session")
        rec_labels = record.get("labels")
        if (
            record.get("agent") != agent_id
            or record.get("status") != "completed"
            or type(record.get("depth")) is not int
            or record["depth"] != 1
        ):
            raise Blocked("a dispatch-managed leaf cannot delegate")
        if not isinstance(role, str) or role not in p.delegating_implementers:
            raise Blocked("a dispatch-managed leaf cannot delegate")
        if not isinstance(rec_ws, str) or not rec_ws.strip():
            raise Blocked("delegating caller cannot cross workspaces")
        rec_root_ws = record.get("rootWorkspace", rec_ws)
        if not isinstance(rec_root_ws, str) or not rec_root_ws.strip():
            raise Blocked("delegating caller record mismatch")
        if not isinstance(root, str) or not UUID_RE.fullmatch(root) or root == agent_id:
            raise Blocked("delegating caller root could not be verified")
        if not isinstance(parent_task, str) or not parent_task.strip():
            raise Blocked("delegating caller record mismatch")
        if p.resident is not None:
            try:
                p.resident.reject_non_resident_task(parent_task)
            except Blocked:
                raise Blocked("delegating caller record mismatch") from None
        if task_key != digest(rec_ws, parent_task):
            raise Blocked("delegating caller record mismatch")
        if not isinstance(owner_session, str) or not HEX64_RE.fullmatch(owner_session):
            raise Blocked("delegating caller record mismatch")
        if (
            not isinstance(rec_labels, dict)
            or set(rec_labels) != {p.scope_label, p.profile_label, p.request_label}
            or not all(isinstance(v, str) and v for v in rec_labels.values())
            or not HEX64_RE.fullmatch(rec_labels[p.request_label])
        ):
            raise Blocked("delegating caller record mismatch")
        try:
            override = self._role_prompt(role)
        except OSError:
            raise Blocked("delegating caller role prompt unavailable") from None
        if rec_labels[p.scope_label] != digest(owner_session, task_key, role, None, override):
            raise Blocked("delegating caller record mismatch")
        if expected is not None:
            if (
                role != expected["role"]
                or rec_ws != expected["workspace"]
                or rec_root_ws != expected.get("rootWorkspace", expected["workspace"])
                or root != expected["root"]
                or parent_task != expected["task"]
                or task_key != expected["taskKey"]
                or owner_session != expected["session"]
                or rec_labels[p.scope_label] != expected["scope"]
                or rec_labels[p.profile_label] != expected["profile"]
            ):
                raise Blocked("delegating caller record mismatch")
        if agent_id not in self.state.get("workers", ()):
            raise Blocked("delegating caller lacks a verified dispatch receipt")
        expected_scope = rec_labels[p.scope_label]
        expected_profile = rec_labels[p.profile_label]
        matched = 0
        for tk, tdata in self.state.get("tasks", {}).items():
            pending = tdata.get("pending")
            if isinstance(pending, dict):
                p_choice = pending.get("choice")
                targets_agent = pending.get("agent") == agent_id or (
                    isinstance(p_choice, dict) and p_choice.get("agent") == agent_id
                )
                if targets_agent:
                    allowed_reuse_retry = (
                        allow_pending_task is not None
                        and tk == allow_pending_task
                        and pending.get("owner") == root
                        and pending.get("workspace") == rec_ws
                        and pending.get("stage") in ("subscribe", "send")
                        and isinstance(p_choice, dict)
                        and p_choice.get("action") == "reuse"
                        and p_choice.get("agent") == agent_id
                    )
                    if not allowed_reuse_retry:
                        raise Blocked("delegating caller has pending dispatch state")
            for fk, fdata in tdata.get("frames", {}).items():
                for entry in fdata.get("completed", {}).values():
                    if isinstance(entry, dict) and entry.get("agent") == agent_id:
                        if (
                            tk != task_key
                            or fk != expected_scope
                            or entry.get("profile") != expected_profile
                        ):
                            raise Blocked("delegating caller state is ambiguous across tasks or scopes")
                        matched += 1
        if matched < 1:
            raise Blocked("delegating caller lacks a verified dispatch receipt")
        if caller_row is not None:
            raw_labels = caller_row.get("labels", {})
            if _scoped_labels(raw_labels, p.label_prefix) != rec_labels:
                raise Blocked("delegating caller labels mismatch")
            if "paseo.parent-agent-id" in raw_labels and raw_labels["paseo.parent-agent-id"] != root:
                raise Blocked("delegating caller parent mismatch")
            if caller_row.get("parentAgentId") is not None and caller_row.get("parentAgentId") != root:
                raise Blocked("delegating caller parent mismatch")
        return {
            "agent": agent_id,
            "role": role,
            "workspace": rec_ws,
            **({"rootWorkspace": rec_root_ws} if "rootWorkspace" in record else {}),
            "root": root,
            "task": parent_task,
            "taskKey": task_key,
            "session": owner_session,
            "depth": 1,
            "status": "completed",
            "labels": dict(rec_labels),
        }

    def _matches_delegating_record(self, agent_id, expected, row):
        try:
            self._check_delegating_record(
                agent_id,
                expected=expected,
                allow_pending_task=expected["taskKey"],
                caller_row=row,
            )
            return True
        except Blocked:
            return False

    def _verify_delegating_caller(self, caller, workspace, task, all_agents,
                                  caller_row, caller_snap, managed):
        record = self._check_delegating_record(caller, caller_row=caller_row)
        rec_ws = record["workspace"]
        if rec_ws != workspace:
            raise Blocked("delegating caller cannot cross workspaces")
        if caller_row.get("workspaceId") != rec_ws or (
            caller_snap.get("workspaceId") is not None and caller_snap.get("workspaceId") != rec_ws
        ):
            raise Blocked("delegating caller cannot cross workspaces")
        root = record["root"]
        root_ws = record.get("rootWorkspace", rec_ws)
        parent_task = record["task"]
        if caller_snap.get("parentAgentId") != root:
            raise Blocked("delegating caller parent mismatch")

        root_matches = [a for a in all_agents if a.get("agentId") == root]
        if len(root_matches) != 1:
            raise Blocked(
                "root coordinator ambiguous or unavailable"
                if root_matches
                else "root coordinator unavailable"
            )
        root_row = root_matches[0]
        if root_row.get("workspaceId") != root_ws:
            raise Blocked("root coordinator unavailable in requested workspace")
        root_status = str(root_row.get("status") or "").lower()
        if root_row.get("archivedAt") or root_row.get("archived") is True or root_status not in LIVE:
            raise Blocked("root coordinator is not live")
        root_raw_labels = root_row.get("labels", {})
        if (
            root in managed
            or _scoped_labels(root_raw_labels, self.policy.label_prefix)
            or "paseo.parent-agent-id" in root_raw_labels
        ):
            raise Blocked("root coordinator must be unmanaged")
        if root_row.get("parentAgentId") is not None:
            raise Blocked("root coordinator must not have a parent agent")
        root_snapshot = self.call("get_agent_status", agentId=root)
        root_snap = root_snapshot.get("snapshot") if isinstance(root_snapshot, dict) else None
        root_snap_status = str((root_snapshot or {}).get("status") or "").lower()
        if (
            not isinstance(root_snap, dict)
            or root_snap.get("id") != root
            or root_snap.get("archived")
            or root_snap_status not in LIVE
        ):
            raise Blocked("root coordinator is not live")
        if root_snap.get("workspaceId") is not None and root_snap.get("workspaceId") != root_ws:
            raise Blocked("root coordinator workspace mismatch")
        if root_snap.get("parentAgentId") is not None:
            raise Blocked("root coordinator must not have a parent agent")
        if root_ws != rec_ws:
            self.verify_workspace(rec_ws, root_ws, "root coordinator")

        prefix = subtask_prefix(rec_ws, parent_task, caller)
        if not valid_subtask(task, prefix):
            raise Blocked(f"delegated task must use prefix {prefix}<slug>")
        return record

    def _verify_caller(self, candidate, workspace, source, *, allow_cross=False,
                       allow_delegation=False, task=None):
        all_agents = self.agents(None)
        matches = [agent for agent in all_agents if agent.get("agentId") == candidate]
        if len(matches) != 1:
            if allow_cross:
                raise Blocked(
                    f"{source} agent ambiguous or unavailable"
                    if matches
                    else f"{source} agent unavailable"
                )
            if matches and any(agent.get("workspaceId") == workspace for agent in matches):
                raise Blocked(f"{source} agent ambiguous")
            raise Blocked(f"{source} agent unavailable in requested workspace")
        agent = matches[0]
        if not allow_cross and workspace is not None and agent.get("workspaceId") != workspace:
            raise Blocked(f"{source} agent unavailable in requested workspace")
        parent_ws = agent.get("workspaceId") if allow_cross else workspace
        if allow_cross and (not isinstance(parent_ws, str) or not parent_ws.strip()):
            raise Blocked(f"{source} agent workspace unavailable")
        status = str(agent.get("status") or "").lower()
        if agent.get("archivedAt") or agent.get("archived") is True or status not in LIVE:
            raise Blocked(f"{source} agent is not live")
        snapshot = self.call("get_agent_status", agentId=candidate)
        snap = snapshot.get("snapshot") if isinstance(snapshot, dict) else None
        snap_status = str((snapshot or {}).get("status") or "").lower()
        if (
            not isinstance(snap, dict)
            or snap.get("id") != candidate
            or snap.get("archived")
            or snap_status not in LIVE
        ):
            raise Blocked(f"{source} agent is not live")
        cross = allow_cross and parent_ws != workspace
        if (
            parent_ws is not None
            and snap.get("workspaceId") is not None
            and snap.get("workspaceId") != parent_ws
        ):
            raise Blocked(
                f"{source} agent workspace mismatch"
                if cross
                else f"{source} agent unavailable in requested workspace"
            )
        managed = self._managed_ids()
        raw_labels = agent.get("labels", {})
        pf_labels = _scoped_labels(raw_labels, self.policy.label_prefix)
        is_managed = candidate in managed or bool(pf_labels)
        if is_managed:
            if not allow_delegation:
                raise Blocked("a dispatch-managed leaf cannot delegate")
            if workspace is not None and (
                agent.get("workspaceId") != workspace
                or (snap.get("workspaceId") is not None and snap.get("workspaceId") != workspace)
            ):
                raise Blocked(f"{source} agent unavailable in requested workspace")
            self._delegated = self._verify_delegating_caller(
                candidate, workspace, task, all_agents, agent, snap, managed
            )
        else:
            if self._require_delegated:
                raise Blocked("nested shared dispatch requires a verified delegating caller")
            if (
                agent.get("parentAgentId") is not None
                or snap.get("parentAgentId") is not None
                or "paseo.parent-agent-id" in raw_labels
            ):
                raise Blocked("root coordinator must not have a parent agent")
            self._delegated = None
        if cross:
            self.verify_workspace(workspace, parent_ws, source)
        self._caller_workspace = parent_ws
        agents = (
            [item for item in all_agents if item.get("workspaceId") == workspace]
            if workspace is not None
            else all_agents
        )
        return candidate, agents

    def resolve_caller(self, args, *, allow_delegation=False):
        allow_cross = self._allow_cross_workspace(args)
        env_caller = os.getenv("PASEO_AGENT_ID")
        if env_caller:
            if not isinstance(env_caller, str) or not UUID_RE.fullmatch(env_caller):
                raise Blocked("PASEO_AGENT_ID must be an exact Paseo agent UUID")
            if UUID_RE.fullmatch(args.session or "") and args.session != env_caller:
                raise Blocked("--session UUID conflicts with PASEO_AGENT_ID")
            return self._verify_caller(
                env_caller,
                args.workspace,
                "PASEO_AGENT_ID",
                allow_cross=allow_cross,
                allow_delegation=allow_delegation,
                task=getattr(args, "task", None),
            )
        if not isinstance(args.session, str) or not args.session.strip():
            raise Blocked("supply a stable --session or run in a Paseo agent")
        if UUID_RE.fullmatch(args.session):
            return self._verify_caller(
                args.session,
                args.workspace,
                "session",
                allow_cross=allow_cross,
                allow_delegation=allow_delegation,
                task=getattr(args, "task", None),
            )
        if args.command == "dispatch":
            raise Blocked("dispatch requires PASEO_AGENT_ID or an exact Paseo agent UUID --session")
        self._delegated = None
        self._caller_workspace = None
        return None, None

    def warm(self, args, scope, names, caller=None, agents=None, excluded=()):
        candidates = []
        if agents is None:
            agents = self.agents(args.workspace)
        for agent in agents:
            labels = agent.get("labels", {})
            if caller and agent.get("agentId") == caller:
                if self._delegated is None and _scoped_labels(labels, self.policy.label_prefix):
                    raise Blocked("a dispatch-managed leaf cannot delegate")
                continue
            if agent.get("agentId") in excluded:
                continue
            status = str(agent.get("status") or "").lower()
            if agent.get("archivedAt") or status not in LIVE or labels.get(self.policy.scope_label) != scope:
                continue
            name = labels.get(self.policy.profile_label)
            if name not in names:
                continue
            if agent.get("requiresAttention"):
                raise Blocked("warm agent requires attention")
            if caller and agent.get("parentAgentId") is not None and agent.get("parentAgentId") != caller:
                continue
            snapshot = self.call("get_agent_status", agentId=agent["agentId"])
            snap = snapshot.get("snapshot") if isinstance(snapshot, dict) else None
            snap_status = str((snapshot or {}).get("status") or "").lower()
            if not isinstance(snap, dict) or snap.get("id") != agent["agentId"]:
                raise Blocked("warm agent identity could not be verified")
            if snap.get("archived") or snap_status not in LIVE:
                continue
            if snap.get("workspaceId") is not None and snap.get("workspaceId") != args.workspace:
                continue
            if caller and snap.get("parentAgentId") != caller:
                continue
            model = snap.get("model")
            candidate = {**agent, "model": model}
            if snap.get("provider") is not None:
                candidate["provider"] = snap["provider"]
            else:
                candidate.pop("provider", None)
            candidates.append(candidate)
        if len(candidates) > 1:
            raise Blocked("multiple eligible resident agents")
        return candidates[0] if candidates else None

    def run(self, args, *, collab_prompt=None, alternate_state=None, dispatch_prompt=None, delegated_origin=None):
        from . import collab, ops

        p = self.policy
        resident_cfg = p.resident
        self._delegated = None
        self._caller_workspace = None
        if dispatch_prompt is not None and (
            not self._require_delegated or args.command != "dispatch"
            or args.role not in p.turn_bound_roles or not args.await_notify or delegated_origin is None
        ):
            raise Blocked("in-memory dispatch requires verified delegation")
        if dispatch_prompt is not None:
            _validate_prompt(dispatch_prompt)
        if args.command == "collab":
            return collab.run(self, args, prompt=collab_prompt, alternate=alternate_state)
        if args.command in p.diagnostic_commands:
            if p.ops_runner is not None:
                return p.ops_runner(self, args)
            return ops.run(self, args, policy=p)
        recover = args.command == "recover"
        requested_behavior = getattr(args, "behavior", None)
        cancel_subscription = getattr(args, "cancel_subscription", None) if recover else None
        if recover:
            if cancel_subscription is not None:
                if (
                    not isinstance(cancel_subscription, str)
                    or not cancel_subscription.strip()
                    or cancel_subscription != cancel_subscription.strip()
                ):
                    raise Blocked("--cancel-subscription requires an exact child ID")
                if (
                    args.confirmed_not_sent
                    or args.dry_run
                    or args.prepare_notify
                    or args.await_notify
                    or args.refresh
                    or requested_behavior is not None
                ):
                    raise Blocked(
                        "--cancel-subscription cannot be combined with other recovery or dispatch flags"
                    )
            elif args.confirmed_not_sent or args.dry_run or args.prepare_notify:
                raise Blocked("recover only resumes verified unsent subscription work")
            args.command = "dispatch"
            args.await_notify = cancel_subscription is None
        if args.command == "dispatch" and args.prepare_notify:
            args.dry_run = True
        explicit = None if cancel_subscription is not None else route_override(args.role, policy=p)
        review = args.role in p.review_roles
        if (args.workspace is None) != (args.task is None) or any(
            value is not None and not value.strip() for value in (args.workspace, args.task)
        ):
            raise Blocked("provide both a nonempty workspace and task")
        is_resident = resident_cfg is not None and args.role in resident_cfg.roles
        if args.command == "dispatch" and resident_cfg is not None:
            if is_resident:
                args.task = resident_cfg.normalize_task(args.task)
            else:
                resident_cfg.reject_non_resident_task(args.task)
        allow_cross = self._allow_cross_workspace(args)
        allow_delegation = args.command == "dispatch" and args.role in p.subdelegation_roles
        caller, verified_agents = self.resolve_caller(args, allow_delegation=allow_delegation)
        expected_delegated = self._delegated
        if self._require_delegated and expected_delegated is None:
            raise Blocked("nested shared dispatch requires a verified delegating caller")

        turn_bound = expected_delegated is not None and args.role in p.turn_bound_roles
        grant_at = None
        grant_binding = None
        invocation_binding = None
        invocation = None
        if dispatch_prompt is not None:
            server, tool = p.delegated_mcp
            worker_pid, daemon_pid = delegated_origin
            invocation = {
                "server": server, "tool": tool, "workerPid": worker_pid, "daemonPid": daemon_pid,
                "args": {"role": args.role, "workspace": args.workspace, "task": args.task, "message": dispatch_prompt},
            }

        def check_turn_grant():
            nonlocal grant_at, grant_binding, invocation_binding
            if not turn_bound:
                return
            if not args.await_notify and cancel_subscription is None:
                raise Blocked("turn-bound delegation requires --await-notify")
            if invocation is None:
                grant_at, marker = collab.verify_turn_grant(
                    self, expected_delegated, token=getattr(args, "grant", None), role=args.role,
                )
            else:
                grant_at, marker, call = collab.verify_invocation_grant(
                    self, expected_delegated, role=args.role, invocation=invocation,
                )
                if invocation_binding is not None and call != invocation_binding:
                    raise Blocked("verified tool invocation changed during dispatch")
                invocation_binding = call
            binding = digest(marker, args.role)
            if grant_binding is not None and grant_binding != binding:
                raise Blocked("delivered reader grant changed during dispatch")
            grant_binding = binding

        def check_grant_time():
            if grant_at is not None:
                collab.check_turn_expiry(self, grant_at)

        def mutation_options():
            return collab.mutation_deadline(grant_at) if grant_at is not None else {}

        def restore_pending(previous_pending):
            if previous_pending is None:
                task.pop("pending", None)
            else:
                task["pending"] = previous_pending
            self.persist()

        def persist_before_dispatch(previous_pending):
            self.persist()
            try:
                check_grant_time()
            except Blocked:
                # The wire call was never attempted. Preserve the verified
                # unsent checkpoint rather than manufacture an uncertain send.
                restore_pending(previous_pending)
                raise

        check_turn_grant()
        session_input = (
            resident_cfg.session_id(args.session, caller)
            if is_resident and resident_cfg.session_id is not None
            else args.session
        )
        session = digest(session_input, caller)
        task_key = digest(args.workspace, args.task)
        if cancel_subscription is None:
            self.session_state = self.state.setdefault("sessions", {}).setdefault(session, {})
            tasks = self.state.setdefault("tasks", {})
            task = tasks.get(task_key, {})
        else:
            self.session_state = {}
            tasks = self.state.get("tasks", {})
            task = tasks.get(task_key, {}) if isinstance(tasks, dict) else {}
        if cancel_subscription is None and "readerGrant" in task and task["readerGrant"] != grant_binding:
            raise Blocked("reader task belongs to a different delivered grant")
        if dispatch_prompt is not None and task and "readerGrant" not in task:
            raise Blocked("a fresh task key is required for the delegated reader bridge")
        if invocation_binding is not None:
            previous_call = task.get("readerCallSeq", -1)
            if type(previous_call) is not int or invocation_binding["seq"] <= previous_call:
                raise Blocked("tool invocation was already consumed or superseded")
        if args.command == "select-profile":
            profile, names, _ = self.profile(args, explicit, set())
            return summary(profile, names, launch_settings(profile, None))

        if (review and not args.frame) or (not review and (args.frame or args.delta is not None)):
            raise Blocked("--frame is required and reserved for independent review")
        if args.delta is not None and args.delta < 1:
            raise Blocked("--delta requires a positive round")
        if args.confirmed_not_sent and args.dry_run:
            raise Blocked("--confirmed-not-sent requires an actual dispatch")
        prompt = dispatch_prompt if dispatch_prompt is not None else read_prompt(args.prompt_file)
        full_prompt = read_prompt(args.full_prompt_file) if args.full_prompt_file else None
        prompt_path = None if is_resident else self._role_prompt_path(args.role)
        override = None if is_resident else self._role_prompt(args.role)
        role_scope = resident_cfg.scope_role if is_resident else args.role
        scope = digest(session, task_key, role_scope, args.frame, override)
        pending = task.get("pending") if isinstance(task, dict) else None
        isolated_resident = False
        if is_resident and p.lookup_scope_fn is not None:
            from .lookup import requires_queue

            isolated_resident = requires_queue(self.state, args.workspace, args.task, caller)
            if isolated_resident:
                if requested_behavior == "steer":
                    raise Blocked("use queue delivery while the resident has an isolated lookup")
                requested_behavior = "queue"
        legacy = False
        tier = args.role in p.delegating_implementers or args.role == "small-implementer"
        if p.legacy_tier_scope and tier and not override:
            old_scope = digest(session, task_key, p.legacy_tier_scope, None, None)
            old_request = digest(old_scope, None, prompt, full_prompt, args.quota_failed)
            if pending:
                legacy = "implementationRole" not in pending and pending.get("request") == old_request
                if legacy:
                    scope = old_scope
            elif scope != old_scope and cancel_subscription is None:
                old = task.get("frames", {}).get(old_scope, {}).get("completed", {}).get(old_request)
                if old and old["agent"] not in self.state.get("dispatchRecords", {}):
                    return {**old, "action": "already-sent"}
        tier_meta = (
            {"implementationRole": args.role}
            if p.legacy_tier_scope and tier and not legacy
            else {}
        )
        if not args.dry_run and cancel_subscription is None:
            task = tasks.setdefault(task_key, task)
            if dispatch_prompt is not None:
                task["readerGrant"] = grant_binding
                task["readerCallSeq"] = invocation_binding["seq"]
                check_grant_time()
                self.persist()
        if caller and expected_delegated is None and (
            caller in self._managed_ids()
            or any(
                a.get("agentId") == caller and _scoped_labels(a.get("labels", {}), p.label_prefix)
                for a in (verified_agents or ())
            )
        ):
            raise Blocked("a dispatch-managed leaf cannot delegate")
        receipt_prompt = (
            resident_cfg.receipt_prompt(args.role, prompt)
            if is_resident and resident_cfg.receipt_prompt is not None
            else prompt
        )
        if cancel_subscription is not None:
            request = digest(scope, args.delta, receipt_prompt, full_prompt, args.quota_failed)
            pending_choice = pending.get("choice") if isinstance(pending, dict) else None
            pending_agent = pending_choice.get("agent") if isinstance(pending_choice, dict) else None
            if (
                not caller
                or not isinstance(pending, dict)
                or pending.get("stage") != "subscribe"
                or pending.get("owner") != caller
                or pending.get("workspace") != args.workspace
                or pending.get("request") != request
                or not isinstance(pending_choice, dict)
                or pending_choice.get("action") not in ("create", "reuse")
                or not isinstance(pending_agent, str)
                or not pending_agent
                or pending_agent != cancel_subscription
                or ("agent" in pending and pending["agent"] != pending_agent)
            ):
                raise Blocked("no matching pending subscription to cancel")
            if pending_choice["action"] == "create":
                frames = task.setdefault("frames", {})
                if not isinstance(frames, dict):
                    raise Blocked("invalid routing state")
                frame = frames.setdefault(scope, {})
                cancelled = _cancelled_ids(frame)
                cancelled.add(pending_agent)
                frame["cancelled"] = sorted(cancelled)
            del task["pending"]
            self.persist()
            return {"action": "cancelled", "agent": pending_agent, "sent": False}
        if args.dry_run:
            frame = task.get("frames", {}).get(scope, {})
        else:
            frame = task.setdefault("frames", {}).setdefault(scope, {})
        cancelled = _cancelled_ids(frame)
        profiles = self.session_state.get("profiles", {}).get("snapshot", {}).get("profiles", ())
        names = routes_for(args.role, profiles, explicit, policy=p)
        retired = set(frame.get("retired", ()))
        known_failure = not args.quota_failed or args.quota_failed in names
        warm_retired = retired | retired_before(names, args.quota_failed) if known_failure else retired
        attempt = digest(scope, args.delta, receipt_prompt, full_prompt, sorted(warm_retired))
        # Keep the receipt stable across profile reordering and delivery-mode changes.
        request = digest(scope, args.delta, receipt_prompt, full_prompt, args.quota_failed)
        receipts = frame.get("completed", {})
        behavior = requested_behavior or DEFAULT_ACTIVE_TURN_BEHAVIOR

        def resume_behavior():
            # Older checkpoints were written when all delivery used queue.
            saved = pending.get("activeTurnBehavior", "queue")
            if saved not in ACTIVE_TURN_BEHAVIORS:
                raise Blocked("invalid pending active-turn behavior")
            if requested_behavior is not None and requested_behavior != saved:
                raise Blocked("resume with the original --behavior or omit the flag")
            return saved

        share_resident_rules = is_resident and args.role not in p.delegating_implementers

        def root_workspace_meta(workspace):
            return (
                {"rootWorkspace": self._caller_workspace}
                if self._caller_workspace is not None and self._caller_workspace != workspace
                else {}
            )

        def launch_proof(choice, static, creation_attempt):
            version = "resident-launch-rules-v3" if share_resident_rules else "launch-rules-v3"
            role = role_scope if share_resident_rules else args.role
            return digest(version, role, scope, args.workspace, caller,
                          choice["agent"], choice["profile"], creation_attempt, static)

        def deliver(choice, retired, expected=None):
            if choice["agent"] in cancelled:
                raise Blocked("target agent was cancelled; reconcile in Paseo before retrying")
            creating = choice["action"] == "create"
            labels = {p.scope_label: scope, p.profile_label: choice["profile"]}
            if creating:
                labels[p.request_label] = attempt
            _, inventory = self._verify_caller(
                caller,
                args.workspace,
                "caller",
                allow_cross=allow_cross,
                allow_delegation=allow_delegation,
                task=args.task,
            )
            if self._delegated != expected_delegated or (
                self._require_delegated and self._delegated is None
            ):
                raise Blocked("caller delegation state changed before delivery")
            check_turn_grant()
            if is_resident:
                target = resident_cfg.find_candidate(
                    args, caller, inventory, frame, scope, excluded=cancelled
                )
                if not target or target["agentId"] != choice["agent"]:
                    raise Blocked(resident_cfg.changed_error)
                if not creating and target["status"] == "closed":
                    choice.update(resumeOnSend=True, modelSyncDeferred=True)
                else:
                    choice.pop("resumeOnSend", None)
                    choice.pop("modelSyncDeferred", None)
            resume = is_resident and not creating and bool(choice.get("resumeOnSend"))
            current, verified_row = self.verify_child_parent(
                choice["agent"], caller, args.workspace, labels, resume=resume, include_row=True,
            )
            rows = [a for a in inventory if a.get("agentId") == choice["agent"]]
            row = rows[0] if len(rows) == 1 else None
            delegable = False
            if args.role in p.delegating_implementers and expected_delegated is None and not legacy:
                if creating:
                    delegable = True
                else:
                    expected_deleg = dict(
                        role=args.role,
                        workspace=args.workspace,
                        root=caller,
                        task=args.task,
                        taskKey=task_key,
                        session=session,
                        scope=scope,
                        profile=choice["profile"],
                        **root_workspace_meta(args.workspace),
                    )
                    delegable = row is not None and self._matches_delegating_record(
                        choice["agent"], expected_deleg, row
                    )
            guards = guard_parts(
                args.role, review, workspace=args.workspace, task=args.task, caller=choice["agent"],
                delegated=expected_delegated is not None, delegable=delegable, policy=p,
            )
            record = {
                "creating": creating,
                "agent": choice["agent"],
                "role": args.role,
                "workspace": args.workspace,
                "root": caller,
                "task": args.task,
                "taskKey": task_key,
                "session": session,
                "depth": 2 if expected_delegated is not None else 1,
                "labels": dict(labels),
                **(root_workspace_meta(args.workspace) if expected_delegated is None else {}),
            }
            proof = None
            if creating:
                checkpoint = task.get("pending") or {}
                target = checkpoint.get("choice", {})
                proof = checkpoint.get("launchRules")
                static_at_launch = (
                    checkpoint.get("owner") == caller
                    and checkpoint.get("workspace") == args.workspace
                    and checkpoint.get("attempt") == attempt
                    and checkpoint.get("request") == request
                    and target.get("action") == "create"
                    and target.get("profile") == choice["profile"]
                    and (checkpoint.get("agent") if checkpoint.get("stage") == "create"
                         else target.get("agent")) == choice["agent"]
                    and proof == launch_proof(choice, guards[0], attempt)
                )
            else:
                records = self.state.get("dispatchRecords", {})
                creation = records.get(choice["agent"]) if isinstance(records, dict) else None
                live_labels = {
                    key: value for key, value in verified_row["labels"].items()
                    if isinstance(key, str) and key.startswith(p.label_prefix)
                }
                creation_attempt = live_labels.get(p.request_label)
                creation_labels = {**labels, p.request_label: creation_attempt}
                static_at_launch = (
                    isinstance(creation_attempt, str) and HEX64_RE.fullmatch(creation_attempt)
                    and live_labels == creation_labels
                    and self._matches_dispatch_record(creation, record)
                    and creation["labels"] == creation_labels
                    and creation.get("launchRules") == launch_proof(choice, guards[0], creation_attempt)
                )
            brief = build_brief(
                args,
                review,
                prompt,
                full_prompt,
                is_create=creating,
                agent=choice["agent"],
                delegated=expected_delegated is not None,
                delegable=delegable,
                policy=p,
                guards=guards,
                static_at_launch=static_at_launch,
            )
            expected_provider = expected_model = None
            if choice.get("provider") and "/" in choice["provider"]:
                expected_provider, expected_model = choice["provider"].split("/", 1)
            elif expected is not None:
                expected_provider, expected_model = expected
            if allow_cross:
                current_profiles = (
                    self.session_state.get("profiles", {}).get("snapshot", {}).get("profiles", ())
                )
                allowed_names = set(routes_for(args.role, current_profiles, explicit, policy=p))
                if explicit is None and not args.quota_failed:
                    allowed_names.update(receipt["profile"] for receipt in receipts.values())
                if choice["profile"] in retired or (
                    (explicit is not None or current_profiles)
                    and choice["profile"] not in allowed_names
                ):
                    raise Blocked(
                        "worker profile is no longer eligible for this role; reconcile in Paseo before retrying"
                    )
                if (
                    expected_provider
                    and current.get("provider") is not None
                    and current.get("provider") != expected_provider
                ):
                    raise Blocked("worker provider mismatch; reconcile in Paseo before retrying")
                if not isinstance(current.get("model"), str) or not current["model"].strip() or (
                    expected_model and current["model"] != expected_model
                ):
                    raise Blocked("worker model mismatch; reconcile in Paseo before retrying")
            meta = {**tier_meta, "activeTurnBehavior": behavior}
            if creating and static_at_launch:
                meta["launchRules"] = proof
            if allow_cross and expected_provider:
                meta["expectedProvider"] = expected_provider
            if allow_cross and expected_model:
                meta["expectedModel"] = expected_model
            if args.await_notify:
                task["pending"] = {
                    "stage": "subscribe",
                    "owner": caller,
                    "workspace": args.workspace,
                    "attempt": attempt,
                    "request": request,
                    "retired": sorted(retired),
                    "choice": choice.copy(),
                    **meta,
                }
                self.persist()
                subscribed = self.call("is_subscribed", caller=caller, agent=choice["agent"]) is True
                check_grant_time()
                if not subscribed:
                    return {
                        **choice,
                        "action": "subscribe",
                        "sent": False,
                        "handoff": {"tool": "subscribe_agent", "agentId": choice["agent"]},
                    }
            if not creating and not resume and ops.syncable(args.role, choice["profile"], policy=p):
                def before_change():
                    check_turn_grant()
                    return mutation_options()

                options = {"before_change": before_change} if turn_bound else {}
                changed = ops.sync(self, args, caller, choice["agent"], labels, current, policy=p, **options)
                if changed:
                    subscribed = not args.await_notify or self.call(
                        "is_subscribed", caller=caller, agent=choice["agent"],
                    ) is True
                    check_grant_time()
                    if not subscribed:
                        return {
                            **choice,
                            "action": "subscribe",
                            "sent": False,
                            "handoff": {"tool": "subscribe_agent", "agentId": choice["agent"]},
                        }
                    self._verify_caller(
                        caller,
                        args.workspace,
                        "caller",
                        allow_cross=allow_cross,
                        allow_delegation=allow_delegation,
                        task=args.task,
                    )
                    if self._delegated != expected_delegated or (
                        self._require_delegated and self._delegated is None
                    ):
                        raise Blocked("caller delegation state changed before delivery")
            if turn_bound:
                check_turn_grant()
            previous_pending = task.get("pending")
            task["pending"] = {
                "stage": "send",
                "owner": caller,
                "workspace": args.workspace,
                "attempt": attempt,
                "request": request,
                "retired": sorted(retired),
                "choice": choice.copy(),
                **meta,
            }
            persist_before_dispatch(previous_pending)
            grant = None
            if delegable and p.turn_bound_roles and args.await_notify and behavior == "queue":
                grant = uuid4().hex
                brief += (
                    "\n\nThis delivery carries a turn-bound grant for "
                    + ", ".join(sorted(p.turn_bound_roles))
                    + ". Use the same scoped dispatch and --await-notify protocol with --grant "
                    + grant + ". The router verifies this exact active turn in Paseo before use."
                    + f"\nPaseo Flow turn confirmation: {grant}"
                )
            issued_at = self.current_time() if grant else None
            send_options = mutation_options()
            if grant:
                send_options = {"messageId": str(uuid4()), **collab.mutation_deadline(issued_at)}
            try:
                sent = self.call(
                    "send_agent_prompt",
                    agentId=choice["agent"],
                    callerAgentId=caller,
                    prompt=brief,
                    activeTurnBehavior=behavior,
                    **send_options,
                )
                if (not isinstance(sent, dict) or sent.get("success") is not True
                        or (grant and sent.get("deliveryStatus") not in ("sent", "queued"))):
                    raise RuntimeError("missing send acknowledgement")
            except MutationExpired:
                restore_pending(previous_pending)
                raise
            except (RuntimeError, KeyboardInterrupt):
                self.session_state.pop("profiles", None)
                self.persist()
                raise Blocked(
                    "dispatch outcome uncertain; reconcile in Paseo before retrying"
                ) from None
            if sent.get("deliveryStatus") in ("sent", "queued"):
                choice["deliveryStatus"] = sent["deliveryStatus"]
            if isolated_resident and behavior == "queue" and choice.get("deliveryStatus") == "queued":
                choice["activeTurnBehavior"] = behavior
            if grant:
                choice["turnGrant"] = {"tokenHash": digest(grant), "messageId": send_options["messageId"],
                                       "at": issued_at, "roles": sorted(p.turn_bound_roles)}
                choice["grantVerification"] = "on-consumption"
            if creating and static_at_launch:
                record["launchRules"] = proof
            self.complete(
                task,
                frame,
                request,
                choice,
                retired,
                args.delta,
                record=None if legacy else record,
            )
            return {k: v for k, v in choice.items() if k != "turnGrant"}

        if pending and pending.get("stage") == "create" and (
            recover
            or (
                args.await_notify
                and not args.confirmed_not_sent
                and not args.dry_run
                and pending.get("awaited")
                and pending.get("request") == request
            )
        ):
            # The router persisted this stage before creating an empty child.
            # It always records "send" before the first possible prompt delivery.
            if (
                pending.get("request") != request
                or pending.get("owner") != caller
                or pending.get("workspace") != args.workspace
                or pending["choice"]["action"] != "create"
            ):
                raise Blocked("unverified create receipt")
            behavior = resume_behavior()
            attempt = pending["attempt"]
            matches = [a for a in verified_agents if a.get("labels", {}).get(p.request_label) == attempt]
            if len(matches) != 1:
                raise Blocked("cannot prove one existing empty child")
            child = matches[0]
            if (
                child.get("status") != "idle"
                or child.get("lastUserMessageAt", "unknown") is not None
                or child.get("waitingOn") != 0
                or pending.get("agent", child["agentId"]) != child["agentId"]
            ):
                raise Blocked("cannot prove empty idle child")
            return deliver(
                {**pending["choice"], "agent": child["agentId"]},
                set(pending["retired"]),
                expected=(pending.get("expectedProvider"), pending.get("expectedModel")),
            )
        if recover and (not pending or pending.get("stage") != "subscribe"):
            raise Blocked("no verified unsent subscription to recover")
        if pending and pending.get("stage") == "subscribe":
            if (
                not args.await_notify
                or args.dry_run
                or args.confirmed_not_sent
                or pending["request"] != request
                or pending.get("owner") != caller
                or pending.get("workspace") != args.workspace
            ):
                raise Blocked("resume the original --await-notify dispatch to the pending child")
            behavior = resume_behavior()
            attempt = pending["attempt"]
            return deliver(
                pending["choice"].copy(),
                set(pending["retired"]),
                expected=(pending.get("expectedProvider"), pending.get("expectedModel")),
            )
        if pending and not args.confirmed_not_sent:
            raise Blocked("dispatch outcome uncertain; reconcile in Paseo before retrying")
        if args.confirmed_not_sent:
            same_request = pending and (
                pending["request"] == request
                if "request" in pending
                else pending["attempt"] == attempt
            )
            if not same_request:
                raise Blocked("reconciliation requires the same pending attempt")
            behavior = resume_behavior()
            attempt = pending["attempt"]
            stage = pending.get("stage")
            if stage is None:
                matches = [
                    a
                    for a in self.agents(args.workspace)
                    if a.get("labels", {}).get(p.request_label) == attempt
                ]
                if len(matches) > 1 or (matches and pending["choice"]["action"] != "create"):
                    raise Blocked("inconsistent Paseo dispatch receipt")
                if matches:
                    agent_id = matches[0]["agentId"]
                    if agent_id in cancelled:
                        raise Blocked("target agent was cancelled; reconcile in Paseo before retrying")
                    self.verify_child_parent(agent_id, caller, args.workspace)
                    choice = {**pending["choice"], "agent": agent_id}
                    self.complete(
                        task,
                        frame,
                        request,
                        choice,
                        set(pending.get("retired", warm_retired)),
                        args.delta,
                    )
                    return {**choice, "action": "already-sent"}
            elif stage in ("create", "send"):
                choice = pending["choice"].copy()
                target = pending.get("agent") if stage == "create" else choice.get("agent")
                if stage == "send" and not target:
                    raise Blocked("missing pending delivery target")
                if choice["action"] == "create":
                    matches = [
                        a["agentId"]
                        for a in self.agents(args.workspace)
                        if a.get("labels", {}).get(p.request_label) == attempt
                    ]
                    if len(matches) > 1 or (target and matches != [target]):
                        raise Blocked("inconsistent Paseo dispatch receipt")
                    if matches:
                        target = matches[0]
                elif stage == "create" or choice["action"] != "reuse":
                    raise Blocked("inconsistent Paseo dispatch receipt")
                if target:
                    choice["agent"] = target
                    return deliver(
                        choice,
                        set(pending["retired"]),
                        expected=(pending.get("expectedProvider"), pending.get("expectedModel")),
                    )
            else:
                raise Blocked("unknown pending dispatch stage")
        previous = receipts.get(request) or receipts.get(attempt)
        if previous:
            return {**{k: v for k, v in previous.items() if k != "turnGrant"}, "action": "already-sent"}
        if expected_delegated is None and collab.active_pair_for_task(
            (self.state,) if alternate_state is None else (self.state, alternate_state),
            args.workspace,
            caller,
            task_key,
            args.frame,
        ):
            raise Blocked(
                "task has an active collaboration; wait for completion or close it before dispatching"
            )

        warm_names = set(names)
        if explicit is None and not args.quota_failed and not is_resident:
            warm_names.update(receipt["profile"] for receipt in receipts.values())
        if is_resident:
            resident = resident_cfg.find_candidate(
                args, caller, verified_agents, frame, scope, excluded=cancelled
            )
            if resident:
                if not known_failure or resident_cfg.profile_name not in warm_names - warm_retired:
                    raise Blocked(resident_cfg.missing_error)
                if args.dry_run:
                    self.verify_child_parent(
                        resident["agentId"],
                        caller,
                        args.workspace,
                        {p.scope_label: scope, p.profile_label: resident_cfg.profile_name},
                        resume=resident["status"] == "closed",
                    )
        else:
            resident = (
                self.warm(
                    args,
                    scope,
                    warm_names - warm_retired,
                    caller=caller,
                    agents=verified_agents,
                    excluded=cancelled,
                )
                if known_failure
                else None
            )
        if review and resident and args.delta is None:
            raise Blocked("review frame already has an agent; use --delta or a new frame")
        if review and resident and args.quota_failed:
            raise Blocked("a replacement reviewer is already active in this frame")
        if (
            review
            and args.delta is not None
            and args.delta <= frame.get("lastDelta", 0)
            and not args.quota_failed
        ):
            raise Blocked("review delta round must increase")
        if not resident and review and args.delta is not None and full_prompt is None:
            raise Blocked("fresh review requires --full-prompt-file")

        if resident:
            retired = warm_retired
            choice = {
                "action": "reuse",
                "profile": resident["labels"][p.profile_label],
                "agent": resident["agentId"],
            }
            if is_resident and args.dry_run and resident["status"] == "closed":
                choice.update(resumeOnSend=True, modelSyncDeferred=True)
        else:
            profile, names, retired = self.profile(args, explicit, retired)
            launch_static, _ = guard_parts(
                args.role, review, workspace=args.workspace, task=args.task,
                delegated=expected_delegated is not None, policy=p, for_launch=True,
            )
            settings = launch_settings(profile, override, static=launch_static)
            choice = {"action": "create", **summary(profile, names, settings)}
        if args.dry_run:
            delegable = False
            if args.role in p.delegating_implementers and expected_delegated is None and not legacy:
                if choice["action"] == "create":
                    delegable = True
                else:
                    expected_deleg = dict(
                        role=args.role,
                        workspace=args.workspace,
                        root=caller,
                        task=args.task,
                        taskKey=task_key,
                        session=session,
                        scope=scope,
                        profile=choice["profile"],
                        **root_workspace_meta(args.workspace),
                    )
                    delegable = self._matches_delegating_record(
                        choice["agent"], expected_deleg, resident
                    )
            if p.turn_guard_fn is not None:
                rendered_guard = p.turn_guard_fn(
                    args.role,
                    review,
                    workspace=args.workspace,
                    task=args.task,
                    caller=choice.get("agent"),
                    delegated=expected_delegated is not None,
                    delegable=delegable,
                )
            elif p.split_guard_fn is not None:
                rendered_guard = "\n\n".join(filter(None, guard_parts(
                    args.role, review, workspace=args.workspace, task=args.task,
                    caller=choice.get("agent"), delegated=expected_delegated is not None,
                    delegable=False, policy=p,
                )))
            else:
                rendered_guard = turn_guard(
                    args.role,
                    review,
                    workspace=args.workspace,
                    task=args.task,
                    caller=choice.get("agent"),
                    delegated=expected_delegated is not None,
                    delegable=delegable,
                    policy=p,
                )
            preview = {
                **choice,
                "dry_run": True,
                "turnGuard": rendered_guard,
            }
            if args.prepare_notify:
                preview["handoff"] = {"next": "--await-notify"}
            if is_resident and resident_cfg.turn_prompt is not None:
                turn_text, turn_path = resident_cfg.turn_prompt(args.role)
                if turn_text and turn_path is not None:
                    preview["turnPromptPath"] = str(turn_path)
            if choice["action"] == "create":
                preview["labels"] = {p.scope_label: scope, p.profile_label: profile["name"]}
                if override is not None and prompt_path is not None:
                    preview["rolePromptPath"] = str(prompt_path)
            return preview

        if pending and pending["choice"] != choice:
            raise Blocked("pending dispatch target or profile changed; reconcile in Paseo")
        if not pending:
            attempt = (
                digest(request, "cancelled", sorted(cancelled))
                if cancelled
                else request
            )
        if resident:
            return deliver(choice, retired, expected=(resident.get("provider"), resident.get("model")))

        if not caller:
            raise Blocked("real dispatch requires a verified caller agent")
        if turn_bound:
            check_turn_grant()
        previous_pending = task.get("pending")
        task["pending"] = {
            "stage": "create",
            "owner": caller,
            "workspace": args.workspace,
            "awaited": args.await_notify,
            **tier_meta,
            "activeTurnBehavior": behavior,
            "attempt": attempt,
            "request": request,
            "retired": sorted(retired),
            "choice": choice.copy(),
        }
        persist_before_dispatch(previous_pending)
        try:
            create_args = dict(
                workspaceId=args.workspace,
                title=f"{p.title_prefix} {args.role}",
                provider=choice["provider"],
                settings=settings,
                labels={p.scope_label: scope, p.profile_label: profile["name"], p.request_label: attempt},
                callerAgentId=caller,
            )
            result = self.call("create_agent", **create_args, **mutation_options())
            agent = result.get("agentId") if isinstance(result, dict) else None
            if not isinstance(agent, str) or not agent:
                raise RuntimeError("missing create acknowledgement")
            task["pending"]["agent"] = agent
            self.persist()
            if agent in cancelled:
                raise Blocked(
                    "created agent matches a cancelled child; reconcile in Paseo before retrying"
                )
            if result.get("workspaceId", args.workspace) != args.workspace:
                raise RuntimeError("missing create acknowledgement")
            if "parentAgentId" in result and result["parentAgentId"] != caller:
                raise Blocked("created agent parent mismatch; reconcile in Paseo before retrying")
            choice["agent"] = agent
            if fixed_rules_installed(settings.get("systemPrompt", ""), launch_static) and not any(
                a.get("agentId") == agent or a.get("labels", {}).get(p.request_label) == attempt
                for a in verified_agents
            ):
                task["pending"]["launchRules"] = launch_proof(choice, launch_static, attempt)
                self.persist()
        except MutationExpired:
            restore_pending(previous_pending)
            raise
        except Blocked:
            self.session_state.pop("profiles", None)
            self.persist()
            raise
        except (RuntimeError, KeyboardInterrupt):
            self.session_state.pop("profiles", None)
            self.persist()
            raise Blocked("dispatch outcome uncertain; reconcile in Paseo before retrying") from None

        return deliver(choice, retired)

    def _record_dispatch(self, agent_id, record):
        records = self.state.setdefault("dispatchRecords", {})
        if not isinstance(records, dict):
            raise Blocked("invalid routing state")
        existing = records.get(agent_id)
        creating = record["creating"]
        expected = {k: v for k, v in record.items() if k != "creating"}
        if existing is None:
            if creating:
                records[agent_id] = {**expected, "status": "completed"}
            return
        if not isinstance(existing, dict) or existing.get("ambiguous"):
            records[agent_id] = {"agent": agent_id, "ambiguous": True}
            return
        if not self._matches_dispatch_record(existing, record):
            records[agent_id] = {**existing, "ambiguous": True}

    def _matches_dispatch_record(self, existing, expected):
        if not isinstance(existing, dict) or existing.get("ambiguous"):
            return False
        p = self.policy
        creating = expected["creating"]
        old_role, new_role = existing.get("role"), expected["role"]
        resident_alias = (
            not creating and p.resident is not None
            and isinstance(old_role, str) and old_role in p.resident.roles and new_role in p.resident.roles
            and old_role not in p.delegating_implementers and new_role not in p.delegating_implementers
            and expected["labels"][p.profile_label] == p.resident.profile_name
        )
        return (
            existing.get("status") == "completed"
            and existing.get("agent") == expected["agent"]
            and (old_role == new_role or resident_alias)
            and existing.get("workspace") == expected["workspace"]
            and existing.get("rootWorkspace", existing.get("workspace"))
            == expected.get("rootWorkspace", expected.get("workspace"))
            and existing.get("root") == expected["root"]
            and existing.get("task") == expected["task"]
            and existing.get("taskKey") == expected["taskKey"]
            and existing.get("session") == expected["session"]
            and type(existing.get("depth")) is int
            and existing.get("depth") == expected["depth"]
            and isinstance(existing.get("labels"), dict)
            and existing["labels"].get(self.policy.scope_label) == expected["labels"][self.policy.scope_label]
            and existing["labels"].get(self.policy.profile_label) == expected["labels"][self.policy.profile_label]
            and (not creating or existing["labels"] == expected["labels"])
        )

    def complete(self, task, frame, attempt, choice, retired, delta, record=None):
        del task["pending"]
        workers = self.state.setdefault("workers", [])
        if choice["agent"] not in workers:
            workers.append(choice["agent"])
        if record is not None:
            self._record_dispatch(choice["agent"], record)
        frame.setdefault("completed", {})[attempt] = choice
        frame["retired"] = sorted(retired)
        if delta is not None:
            frame["lastDelta"] = max(delta, frame.get("lastDelta", 0))
        self.persist()


def summary(profile, names, settings):
    out = {
        "profile": profile["name"],
        "provider": f'{profile["provider"]}/{profile["model"]}',
        "fallback": profile["name"] != names[0],
        "mode": settings.get("modeId"),
    }
    if "thinkingOptionId" in settings:
        out["thinkingOptionId"] = settings["thinkingOptionId"]
    if "features" in settings:
        out["features"] = settings["features"]
    return out


def _home_journals():
    host, supplied = os.getenv("PASEO_HOST"), os.getenv("PASEO_HOME")
    default_path = Path.home() / ".paseo"
    default = str(default_path.resolve())
    home = str(Path(supplied).expanduser().resolve()) if supplied else default
    binding = [host, home]
    if home != default:
        return digest(host, home), None, binding
    implicit, explicit = digest(host, None), digest(host, str(default_path))
    # Prefer the implicit default for new work and keep the explicit default
    # available for work already journaled there.
    return implicit, explicit, binding


def routing_stem(directory, args, *, policy=None, load_json_fn=None, journals=None):
    """Follow the creator's journal when Paseo exports its implicit default home."""
    p = policy or DEFAULT_POLICY
    reader = load_json_fn or load_json
    current, other, _ = journals if journals is not None else _home_journals()
    if (
        other is None
        or args.command not in {"dispatch", "recover"}
        or args.role not in p.subdelegation_roles
    ):
        return current
    # Older installations may have pending work in both journals. Never merge
    # them or change a root's route. entry reloads the chosen file under lock.
    caller = os.getenv("PASEO_AGENT_ID") or args.session
    alternate = reader(directory / f"{other}.json", {})
    if caller not in alternate.get("dispatchRecords", {}):
        return current
    local = reader(directory / f"{current}.json", {})
    if caller in local.get("dispatchRecords", {}) or caller in local.get("workers", ()):
        raise Blocked("ambiguous caller across default Paseo home journals")
    return other


def _check_journal_binding(state, binding):
    if not isinstance(state, dict) or ("journalHome" in state and state["journalHome"] != binding):
        raise Blocked("routing journal home does not match the selected Paseo home")


def _has_task_receipts(state, key):
    task = state.get("tasks", {}).get(key, {})
    return bool(task.get("pending") or any(task.get("frames", {}).values()))


def _check_unclassified_journals(directory, reader, known, binding, args, *, pairs=(), task_key=None,
                                 related_agents=(), related_tasks=()):
    """Opaque legacy stems cannot establish ownership from their filename."""
    caller = os.getenv("PASEO_AGENT_ID") or args.session
    agents = {caller, *related_agents}
    tasks = set(related_tasks)
    pair_id = None
    lookup_id = None
    if args.command == "collab":
        pair_id = getattr(args, "pair", None)
        if args.collab_action == "pair":
            agents.update((args.implementer, args.reviewer))
            tasks.update((args.task, args.review_task))
        for pair in pairs:
            agents.update((pair["implementer"], pair["reviewer"], pair["root"]))
            tasks.update((pair["task"], pair["reviewTask"]))
        if args.collab_action.startswith("lookup-"):
            lookup_id = getattr(args, "lookup", None)
    keys = {digest(args.workspace, task) for task in tasks}
    if task_key is not None:
        keys.add(task_key)
    for path in directory.glob("*.json"):
        if path.stem in known or not HEX64_RE.fullmatch(path.stem):
            continue
        state = reader(path, {})
        owner = state.get("journalHome")
        if (
            isinstance(owner, list) and len(owner) == 2 and isinstance(owner[1], str) and owner != binding
            and (
                path.stem == digest(*owner)
                or (owner[1] == str((Path.home() / ".paseo").resolve()) and path.stem in (
                    digest(owner[0], None), digest(owner[0], str(Path.home() / ".paseo")),
                ))
            )
        ):
            # A stamped journal outside the selected family belongs to a different home or host.
            continue
        legacy_pairs = state.get("collabPairs", {})
        legacy_lookups = state.get("residentLookups", {})
        if (
            agents.intersection(state.get("dispatchRecords", {}))
            or agents.intersection(state.get("workers", ()))
            or any(_has_task_receipts(state, key) for key in keys)
            or pair_id in legacy_pairs
            or lookup_id in legacy_lookups
            or any(
                row["workspace"] == args.workspace
                and agents.intersection((row["implementer"], row["resident"]))
                for row in legacy_lookups.values()
            )
            or any(
                pair["workspace"] == args.workspace
                and agents.intersection((pair["implementer"], pair["reviewer"]))
                for pair in legacy_pairs.values()
            )
        ):
            raise Blocked("related receipts in an unclassified Paseo home journal; reconcile before retrying")


def _shared_nested_caller(path, args, *, policy=None, load_json_fn=None):
    """Return caller UUID if eligible for a shared host lock, else None."""
    p = policy or DEFAULT_POLICY
    reader = load_json_fn or load_json
    if args.command not in {"dispatch", "recover"} or args.role not in p.subdelegation_roles:
        return None
    env_caller = os.getenv("PASEO_AGENT_ID")
    if env_caller:
        if not isinstance(env_caller, str) or not UUID_RE.fullmatch(env_caller) or (
            UUID_RE.fullmatch(args.session or "") and args.session != env_caller
        ):
            return None
        caller_id = env_caller
    elif isinstance(args.session, str) and UUID_RE.fullmatch(args.session):
        caller_id = args.session
    else:
        return None
    if not all(isinstance(v, str) and v.strip() for v in (args.workspace, args.task)):
        return None
    peek = reader(path, {})
    if not isinstance(peek, dict):
        return None
    workers = peek.get("workers")
    records = peek.get("dispatchRecords")
    if not isinstance(workers, list) or caller_id not in workers or not isinstance(records, dict):
        return None
    rec = records.get(caller_id)
    if (
        not isinstance(rec, dict)
        or rec.get("ambiguous")
        or rec.get("agent") != caller_id
        or rec.get("status") != "completed"
        or type(rec.get("depth")) is not int
        or rec["depth"] != 1
        or rec.get("role") not in p.delegating_implementers
        or rec.get("workspace") != args.workspace
        or not isinstance(rec.get("task"), str)
        or not valid_subtask(args.task, subtask_prefix(rec["workspace"], rec["task"], caller_id))
    ):
        return None
    return caller_id


def _snapshot_owned(state, session_key, task_key):
    sessions = state.get("sessions") if isinstance(state.get("sessions"), dict) else {}
    tasks = state.get("tasks") if isinstance(state.get("tasks"), dict) else {}
    workers = state.get("workers") if isinstance(state.get("workers"), list) else []
    records = state.get("dispatchRecords") if isinstance(state.get("dispatchRecords"), dict) else {}
    return (
        session_key in sessions,
        copy.deepcopy(sessions.get(session_key)),
        task_key in tasks,
        copy.deepcopy(tasks.get(task_key)),
        {w for w in workers if isinstance(w, str)},
        copy.deepcopy(records),
    )


def _merge_owned(latest, state, baseline, session_key, task_key):
    has_s, base_s, has_t, base_t, base_w, base_r = baseline
    changed = False

    def merge_slice(top, key, had, base, nonempty):
        nonlocal changed
        cur_map = state.get(top) if isinstance(state.get(top), dict) else {}
        if key not in cur_map:
            return had, base
        cur = cur_map[key]
        if not ((cur != base) if had else nonempty(cur)):
            return had, base
        target = latest.setdefault(top, {})
        if not isinstance(target, dict):
            raise Blocked("invalid routing state")
        if (key in target) != had or (had and target[key] != base):
            raise Blocked("concurrent routing state conflict")
        target[key] = copy.deepcopy(cur)
        changed = True
        return True, copy.deepcopy(cur)

    has_s, base_s = merge_slice("sessions", session_key, has_s, base_s, bool)
    has_t, base_t = merge_slice(
        "tasks",
        task_key,
        has_t,
        base_t,
        lambda t: bool(
            isinstance(t, dict) and (t.get("pending") or any(f for f in t.get("frames", {}).values()))
        ),
    )
    cur_workers = state.get("workers") if isinstance(state.get("workers"), list) else []
    added_w = [w for w in cur_workers if isinstance(w, str) and w not in base_w]
    if added_w:
        latest_workers = latest.setdefault("workers", [])
        if not isinstance(latest_workers, list):
            raise Blocked("invalid routing state")
        for w in added_w:
            if w not in latest_workers:
                latest_workers.append(w)
        base_w = base_w | set(added_w)
        changed = True
    cur_records = state.get("dispatchRecords") if isinstance(state.get("dispatchRecords"), dict) else {}
    changed_r = {k: v for k, v in cur_records.items() if k not in base_r or v != base_r[k]}
    if changed_r:
        latest_records = latest.setdefault("dispatchRecords", {})
        if not isinstance(latest_records, dict):
            raise Blocked("invalid routing state")
        for k, v in changed_r.items():
            if (k in latest_records) != (k in base_r) or (
                k in base_r and latest_records[k] != base_r[k]
            ):
                raise Blocked("concurrent routing state conflict")
            latest_records[k] = copy.deepcopy(v)
            base_r[k] = copy.deepcopy(v)
        changed = True
    return changed, (has_s, base_s, has_t, base_t, base_w, base_r)


def entry(args, cache, private_directory, *, policy=None, load_json_fn=None,
          delegated_prompt=None, delegated_origin=None):
    try:
        from . import collab, lookup

        p = policy or DEFAULT_POLICY
        if delegated_prompt is not None:
            _validate_prompt(delegated_prompt)
            if (
                args.command != "dispatch" or args.role not in p.turn_bound_roles
                or not args.await_notify or not UUID_RE.fullmatch(os.getenv("PASEO_AGENT_ID", ""))
                or args.session is not None or getattr(args, "grant", None) is not None
                or args.prompt_file is not None or args.full_prompt_file is not None
                or args.dry_run or args.prepare_notify or args.confirmed_not_sent
                or p.delegated_mcp is None
                or not isinstance(delegated_origin, tuple) or len(delegated_origin) != 2
                or any(type(pid) is not int or not 1 < pid < 2**31 for pid in delegated_origin)
                or delegated_origin[0] == delegated_origin[1]
            ):
                raise Blocked("in-memory dispatch requires inherited identity and a trusted invocation")
        elif delegated_origin is not None:
            raise Blocked("an in-memory invocation requires an in-memory prompt")
        reader = load_json_fn or load_json
        if p.transport_loader is not None:
            call = p.transport_loader()
        else:
            from . import paseo_transport

            if p == DEFAULT_POLICY:
                call = paseo_transport.call
            else:
                t_cfg = paseo_transport.TransportConfig(
                    note_prefix=p.note_prefix,
                    request_label=p.request_label,
                    client_id_prefix=p.label_prefix,
                    resume_check_op=p.resident.resume_check_op if p.resident is not None else None,
                )

                def call(name, **kw):
                    return paseo_transport.call(name, config=t_cfg, **kw)

        collaboration = args.command == "collab"
        prompt = None
        if collaboration:
            collab.caller_id(args)
            if args.collab_action == "send":
                prompt = collab.read_message(args)
            elif args.collab_action in lookup.MESSAGE_ACTIONS:
                prompt = lookup.read_message(args)
        else:
            args.session = args.session or os.getenv("PASEO_AGENT_ID")
            if not args.session or not args.session.strip():
                raise Blocked("supply a stable --session or run in a Paseo agent")
        directory = cache / "routing"
        private_directory(directory, create=delegated_prompt is None)
        resident_cfg = p.resident
        is_resident = (
            resident_cfg is not None
            and args.command in {"dispatch", "recover"}
            and args.role in resident_cfg.roles
        )
        diagnostic = args.command in p.diagnostic_commands
        doctor = diagnostic and args.command == "doctor"
        journals = _home_journals()
        current, other, binding = journals
        known = {stem for stem in (current, other) if stem is not None}
        dispatch = args.command in {"dispatch", "recover"}
        routed_key = None
        if dispatch:
            task = resident_cfg.normalize_task(args.task) if is_resident else args.task
            routed_key = digest(args.workspace, task)
        with ExitStack() as stack:
            stem = routing_stem(directory, args, policy=p, load_json_fn=reader, journals=journals)
            path = directory / f"{stem}.json"
            nested_caller = None if is_resident or not dispatch else _shared_nested_caller(
                path, args, policy=p, load_json_fn=reader,
            )
            if delegated_prompt is not None and nested_caller is None:
                raise Blocked("delegated reader dispatch requires a verified first-level caller and scoped task")
            if is_resident:
                # Serialize aliases before inventory discovery, including across host spellings.
                lock_file = resident_cfg.lock_name(
                    os.getenv("PASEO_AGENT_ID") or args.session,
                    args.workspace,
                    args.task,
                )
                ticket_lock = stack.enter_context(_open_routing_file(directory / lock_file, "a"))
                fcntl.flock(ticket_lock, fcntl.LOCK_EX)
            elif nested_caller:
                caller_lock = stack.enter_context(
                    _open_routing_file(directory / f"caller-{stem}-{digest(nested_caller)}.lock", "a")
                )
                fcntl.flock(caller_lock, fcntl.LOCK_EX)
                task_lock = stack.enter_context(
                    _open_routing_file(directory / f"task-{stem}-{digest(args.workspace, args.task)}.lock", "a")
                )
                fcntl.flock(task_lock, fcntl.LOCK_EX)
            selected = known if collaboration or dispatch or doctor else {stem}
            # Writers sample both aliases under the same lock order.
            # Delegated dispatches retain shared locks and per-caller/task isolation.
            if not diagnostic:
                for journal in sorted(selected):
                    lock = stack.enter_context(_open_routing_file(directory / f"{journal}.lock", "a"))
                    fcntl.flock(lock, fcntl.LOCK_SH if nested_caller else fcntl.LOCK_EX)
            states = {journal: reader(directory / f"{journal}.json", {}) for journal in selected}
            for snapshot in states.values():
                _check_journal_binding(snapshot, binding)
            alternate_state = None
            if collaboration:
                stem = collab.journal_stem(args, states, current)
                if other is not None:
                    alternate_state = states[other if stem == current else current]
            elif dispatch and other is not None:
                if nested_caller:
                    if routing_stem(directory, args, policy=p, load_json_fn=reader, journals=journals) != stem:
                        raise Blocked("delegating caller journal changed before routing")
                    if any(
                        _has_task_receipts(snapshot, routed_key)
                        for journal, snapshot in states.items() if journal != stem
                    ):
                        raise Blocked("delegated task receipts conflict across default Paseo home journals")
                else:
                    owners = [
                        journal for journal, snapshot in states.items() if _has_task_receipts(snapshot, routed_key)
                    ]
                    if len(owners) > 1:
                        raise Blocked("task receipts conflict across default Paseo home journals")
                    stem = owners[0] if owners else stem
                alternate_state = states[other if stem == current else current]
            path = directory / f"{stem}.json"
            state = states[stem]
            if collaboration and args.collab_action != "close":
                pairs = state.get("collabPairs", {})
                pair_id = getattr(args, "pair", None)
                if args.collab_action == "status" and pair_id is None:
                    ids = collab.active_pair_ids(pairs, args.workspace, collab.caller_id(args))
                else:
                    ids = [pair_id] if pair_id in pairs else []
                agents, tasks = (), ()
                if args.collab_action.startswith("lookup-"):
                    agents, tasks = lookup.related_dispatches(args, state, p.lookup_scope_fn)
                _check_unclassified_journals(
                    directory, reader, known, binding, args, pairs=(pairs[i] for i in ids),
                    related_agents=agents, related_tasks=tasks,
                )
            elif args.command in {"dispatch", "recover"}:
                _check_unclassified_journals(directory, reader, known, binding, args, task_key=routed_key)
            session_key = digest(args.session, nested_caller) if nested_caller else None
            task_key = digest(args.workspace, args.task) if nested_caller else None
            baseline = (
                _snapshot_owned(state, session_key, task_key)
                if nested_caller and isinstance(state, dict)
                else None
            )

            def atomic_write(payload):
                _check_journal_binding(payload, binding)
                payload["journalHome"] = binding
                temp = directory / uuid4().hex
                try:
                    with _open_routing_file(temp, "x", encoding="utf-8") as stream:
                        json.dump(payload, stream, separators=(",", ":"))
                        stream.flush()
                        os.fsync(stream.fileno())
                    temp.replace(path)
                except BaseException:
                    temp.unlink(missing_ok=True)
                    raise

            def persist():
                nonlocal baseline
                if doctor:
                    raise Blocked("doctor is read-only")
                with _open_routing_file(directory / f"commit-{stem}.lock", "a") as commit_lock:
                    fcntl.flock(commit_lock, fcntl.LOCK_EX)
                    if nested_caller is None:
                        atomic_write(state)
                        return
                    latest = reader(path, {})
                    if not isinstance(latest, dict):
                        raise Blocked("invalid routing state")
                    changed, next_baseline = _merge_owned(
                        latest, state, baseline, session_key, task_key
                    )
                    if changed:
                        atomic_write(latest)
                    baseline = next_baseline

            result = Router(
                call,
                state,
                persist,
                require_delegated=nested_caller is not None,
                policy=p,
                doctor_alternates=(states[other],) if doctor and other is not None else (),
            ).run(args, collab_prompt=prompt, alternate_state=alternate_state,
                  dispatch_prompt=delegated_prompt, delegated_origin=delegated_origin)
        return {"ok": True, **result}, 0
    except Blocked as error:
        return {"ok": False, "reason": str(error)}, 1
    except ImportError:
        return {"ok": False, "reason": "Paseo transport unavailable"}, 1
    except BlockingIOError:
        return {"ok": False, "reason": "this session already has a routing command in progress"}, 1
    except (OSError, RuntimeError, KeyError, TypeError, ValueError, AttributeError):
        return {
            "ok": False,
            "reason": "Paseo discovery, input file, or routing state unavailable",
        }, 1
    except KeyboardInterrupt:
        return {"ok": False, "reason": "interrupted"}, 130
