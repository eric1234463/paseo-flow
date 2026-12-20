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


def syncable(role, name):
    return role in READER_ROLES and name in ("Reader", "Fallback Reader")


def run(router, args):
    caller, agents = router.resolve_caller(args)
    if (
        not caller
        or caller in router.state.get("workers", ())
        or any(a["agentId"] == caller and SCOPE in a.get("labels", {}) for a in agents)
    ):
        raise Blocked("verified coordinator required")
    if args.command == "attach":
        if not UUID_RE.fullmatch(args.agent):
            raise Blocked("full child UUID required")
        router.verify_child_parent(args.agent, caller, args.workspace)
        return attach(args.agent, args.seconds)
    profiles = {p["name"]: p for p in router.call("profile_settings")}
    edges = set(router.call("subscriptions", caller=caller))
    children = []
    pending = []
    owned = set()
    active = set()
    stale = []
    mismatches = []
    for a in agents:
        labels = a.get("labels", {})
        if SCOPE not in labels or labels.get("paseo.parent-agent-id", caller) != caller:
            continue
        aid = a["agentId"]
        info = router.call("get_agent_status", agentId=aid)
        snap = info["snapshot"]
        if snap["id"] != aid or snap.get("parentAgentId") != caller:
            if labels.get("paseo.parent-agent-id") == caller:
                mismatches.append(aid)
            continue
        owned.add(aid)
        if snap.get("archived") or info["status"] == "closed":
            if aid in edges:
                stale.append(aid)
            continue
        active.add(aid)
        name = labels.get(PROFILE)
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
    for task in router.state.get("tasks", {}).values():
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
        if stage == "subscribe" and aid in active:
            action = "resume-original" if aid in edges else "subscribe-then-resume"
        pending.append(dict(agent=aid, stage=stage, action=action))
    return dict(
        children=children,
        pending=pending,
        subscriptionCount=len(edges),
        staleSubscriptions=stale,
        parentMismatches=mismatches,
        unverifiedOutsideScope=len(edges - owned),
    )


def sync(router, args, caller, aid, labels, snap):
    """Change only a verified idle Pi reader at a new delivery boundary."""
    name = labels[PROFILE]
    if not syncable(args.role, name) or snap.get("provider") != "pi":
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
        (p for status, p in selection(fresh, [name], router.now) if status == "selected"),
        None,
    )
    if not eligible or any(
        eligible.get(k) != target.get(k) for k in ("provider", "model", "thinkingOptionId")
    ):
        raise Blocked("model change blocked by eligibility or profile change")
    router.call(
        "sync_model",
        agentId=aid,
        caller=caller,
        workspace=args.workspace,
        labels=labels,
        model=model,
        thinking=thinking,
        previous=snap["model"],
    )
    updated = router.verify_child_parent(aid, caller, args.workspace, labels)
    if updated.get("model") != model or (thinking and updated.get("thinkingOptionId") != thinking):
        raise Blocked("model readback mismatch; no prompt sent")
    return True
