"""Coordinator-only operations. Never replay logs or expose message bodies."""

from collections import Counter
import json
import selectors
import subprocess
import time

from .router import PROFILE, READER_ROLES, SCOPE, UUID_RE, Blocked, selection


def add_commands(commands):
    for name in ("doctor", "attach"):
        cli = commands.add_parser(name, allow_abbrev=False)
        cli.add_argument("--session")
        cli.add_argument("--workspace", required=True)
        if name == "attach":
            cli.add_argument("agent")
            cli.add_argument("--seconds", type=int, choices=range(1, 31), default=5, metavar="1..30")


def count_events(raw):
    counts = Counter()
    errors = invalid = 0
    for line in raw.splitlines():
        try:
            event = json.loads(line)
            if not isinstance(event, dict):
                raise TypeError
        except (ValueError, TypeError, RecursionError):
            invalid += 1
            continue
        kind = event.get("type")
        counts[
            kind
            if kind in ("tool_call", "text", "reasoning", "error", "permission", "status", "message")
            else "other"
        ] += 1
        errors += int(
            bool(event.get("error")) or kind == "error" or event.get("status") in ("failed", "error")
        )
    return dict(events=dict(counts), errors=errors, invalid=invalid)


def attach(agent, seconds):
    limit = 2 * 1024 * 1024
    raw = bytearray()
    end = time.monotonic() + seconds
    with subprocess.Popen(
        ["paseo", "attach", "--json", agent],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    ) as proc:
        try:
            with selectors.DefaultSelector() as sel:
                sel.register(proc.stdout, selectors.EVENT_READ)
                while len(raw) < limit and sel.select(max(0, end - time.monotonic())):
                    chunk = proc.stdout.read1(min(65536, limit - len(raw)))
                    if not chunk:
                        if proc.wait(timeout=2):
                            raise Blocked("attach failed")
                        break
                    raw.extend(chunk)
                    if time.monotonic() >= end:
                        break
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
    return dict(
        agent=agent,
        boundedSample=True,
        byteLimitReached=len(raw) >= limit,
        **count_events(raw),
    )


def syncable(role, name, *, policy=None):
    if policy is not None and policy.syncable_fn is not None:
        return policy.syncable_fn(role, name)
    readers = policy.reader_roles if policy is not None else READER_ROLES
    return role in readers and name in ("Reader", "Fallback Reader")


def run(router, args, *, policy=None, extra_command_handler=None, doctor_extension=None):
    from .router import Policy, Router

    if policy is None:
        raw_policy = getattr(router, "policy", None)
        policy = raw_policy if isinstance(raw_policy, Policy) else None
    scope_label = policy.scope_label if policy is not None else SCOPE
    profile_label = policy.profile_label if policy is not None else PROFILE
    caller, agents = router.resolve_caller(args)
    if (
        not caller
        or caller in router.state.get("workers", ())
        or any(a["agentId"] == caller and scope_label in a.get("labels", {}) for a in agents)
    ):
        raise Blocked("verified coordinator required")
    if extra_command_handler is not None:
        handled = extra_command_handler(args)
        if handled is not None:
            return handled
    if args.command == "attach":
        if not UUID_RE.fullmatch(args.agent):
            raise Blocked("full child UUID required")
        router.verify_child_parent(args.agent, caller, args.workspace)
        return attach(args.agent, args.seconds)
    profiles = {p["name"]: p for p in router.call("profile_settings")}
    edges = set(router.call("subscriptions", caller=caller))
    ext = (
        doctor_extension
        if doctor_extension is not None
        else (policy.resident_doctor if policy is not None else None)
    )
    ext_state = ext.prepare(args, caller) if ext is not None else None
    children = []
    pending = []
    owned = set()
    active = set()
    closed_residents = set()
    stale = []
    mismatches = []
    for a in agents:
        labels = a.get("labels", {})
        if scope_label not in labels or labels.get("paseo.parent-agent-id", caller) != caller:
            continue
        aid = a["agentId"]
        info = router.call("get_agent_status", agentId=aid)
        snap = info["snapshot"]
        if snap["id"] != aid or snap.get("parentAgentId") != caller:
            if labels.get("paseo.parent-agent-id") == caller:
                mismatches.append(aid)
            continue
        owned.add(aid)
        if ext is not None and ext.observe(ext_state, aid, a, labels, info, snap, edges):
            if info["status"] == "closed":
                closed_residents.add(aid)
                continue
        if snap.get("archived") or info["status"] == "closed":
            if aid in edges:
                stale.append(aid)
            continue
        active.add(aid)
        name = labels.get(profile_label)
        p = profiles.get(name)
        drift = not p or any(
            p.get(k) != snap.get(k) for k in ("provider", "model", "thinkingOptionId") if p.get(k)
        )
        children.append(
            dict(
                agent=aid,
                profile=name,
                status=info["status"],
                subscribed=aid in edges,
                model=snap.get("model"),
                expected=p and p.get("model"),
                thinking=snap.get("thinkingOptionId"),
                expectedThinking=p and p.get("thinkingOptionId"),
                drift=drift,
            )
        )
    alternates = router.doctor_alternates if isinstance(router, Router) else ()
    tasks = (task for journal in (router.state, *alternates) for task in journal.get("tasks", {}).values())
    for task in tasks:
        rec = task.get("pending")
        if not rec:
            continue
        aid = rec.get("agent") or rec["choice"].get("agent")
        if aid not in owned and (rec.get("owner"), rec.get("workspace")) != (caller, args.workspace):
            continue
        stage = rec.get("stage", "unknown")
        action = "manual-reconciliation"
        if stage == "create" and rec.get("owner") == caller and rec.get("workspace") == args.workspace:
            action = "check-empty-child"
        if stage == "subscribe" and (aid in active or aid in closed_residents):
            action = "resume-original" if aid in edges else "subscribe-then-resume"
        pending.append(dict(agent=aid, stage=stage, action=action))
    result = dict(
        children=children,
        pending=pending,
        subscriptionCount=len(edges),
        staleSubscriptions=stale,
        parentMismatches=mismatches,
        unverifiedOutsideScope=len(edges - owned),
    )
    if ext is not None:
        result.update(ext.finalize(ext_state))
    return result


def sync(router, args, caller, aid, labels, snap, *, policy=None, syncable_fn=None, before_change=None):
    """Change only a verified idle Pi resident at a new delivery boundary."""
    from .router import Policy

    if policy is None:
        raw_policy = getattr(router, "policy", None)
        policy = raw_policy if isinstance(raw_policy, Policy) else None
    profile_label = policy.profile_label if policy is not None else PROFILE
    check_syncable = syncable_fn or (lambda r, n: syncable(r, n, policy=policy))
    name = labels[profile_label]
    if not check_syncable(args.role, name) or snap.get("provider") != "pi":
        return
    targets = [p for p in router.call("profile_settings") if p["name"] == name]
    if len(targets) != 1 or targets[0]["provider"] != "pi":
        raise Blocked("ambiguous or cross-provider resident change")
    target = targets[0]
    model = target["model"]
    thinking = target.get("thinkingOptionId")
    if model == snap["model"] and (not thinking or thinking == snap.get("thinkingOptionId")):
        return
    if snap.get("status") != "idle" or snap.get("permissions") != []:
        raise Blocked("model change deferred until idle with no permissions")
    # Revalidate eligibility with fresh usage before changing an existing child.
    fresh = router.refresh()["snapshot"]
    eligible = next(
        (
            p
            for status, p in selection(fresh, [name], router.now, policy=policy)
            if status == "selected"
        ),
        None,
    )
    if not eligible or any(
        eligible.get(k) != target.get(k) for k in ("provider", "model", "thinkingOptionId")
    ):
        raise Blocked("model change blocked by eligibility or profile change")
    mutation_options = (before_change() or {}) if before_change is not None else {}
    router.call(
        "sync_model",
        agentId=aid,
        caller=caller,
        workspace=args.workspace,
        labels=labels,
        model=model,
        thinking=thinking,
        previous=snap["model"],
        **mutation_options,
    )
    updated = router.verify_child_parent(aid, caller, args.workspace, labels)
    if updated.get("model") != model or (thinking and updated.get("thinkingOptionId") != thinking):
        raise Blocked("model readback mismatch; no prompt sent")
    return True
