"""Local Paseo CLI transport. Keep prompt bodies and daemon output off stdout."""

import datetime
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import tempfile

from .discovery import sources_for
from .router import REQUEST, UUID_RE, config_dir

HERE = Path(__file__).resolve().parent


def _load_usage_sources():
    path = config_dir() / "usage-sources.json"
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise RuntimeError("Invalid usage-sources.json")
    return data


def _run(argv, data=None):
    try:
        completed = subprocess.run(
            argv,
            input=data or "",
            capture_output=True,
            text=True,
            timeout=40,
            check=True,
        )
        return json.loads(completed.stdout)
    except (OSError, ValueError, subprocess.SubprocessError):
        # Never retry ambiguous writes or return raw errors containing task data.
        raise RuntimeError("Paseo command failed or returned an uncertain result") from None


def _cli(*args):
    return _run(["paseo", *args, "--json"])


def _client(status, request=None):
    # The native run command cannot carry systemPrompt or provider features.
    binary = shutil.which("paseo")
    if not binary:
        raise RuntimeError("Paseo CLI unavailable")
    resources = Path(binary).resolve().parent.parent
    helper = (
        resources.parent
        / "Frameworks/Paseo Helper (Plugin).app/Contents/MacOS/Paseo Helper (Plugin)"
    )
    packages = resources / "app.asar/node_modules/@getpaseo"
    if not helper.is_file() or not status.get("localDaemon"):
        raise RuntimeError("Local Paseo Desktop client unavailable")
    return _run(
        [
            "env",
            "ELECTRON_RUN_AS_NODE=1",
            str(helper),
            str(HERE / "paseo_client.cjs"),
            str(packages),
        ],
        json.dumps(dict(serverId=status["serverId"], home=status["home"], request=request)),
    )


def _stale(entry):
    try:
        fetched = datetime.datetime.fromisoformat(entry["fetchedAt"].replace("Z", "+00:00"))
        age = (datetime.datetime.now(datetime.timezone.utc) - fetched).total_seconds()
        return bool(entry.get("stale")) or not -60 <= age < 1200
    except (KeyError, TypeError, ValueError, AttributeError):
        return True


def _profiles(status, profiles, reports):
    bindings = _load_usage_sources()
    providers = {p["provider"] for p in status["providers"] if p["available"]}
    live_sources = {entry["sourceId"] for entry in reports}
    usage = {}
    for profile in profiles:
        provider = profile["provider"]
        sources = sources_for(profile, bindings, live_sources)
        profile["available"] = provider in providers and sources is not None
        if sources is None:
            profile["blockedReason"] = "unconfigured usage source"
            sources = ["unconfigured"]
        if sources == "unmetered":
            sources = []
        elif (
            not sources
            or not isinstance(sources, list)
            or not all(isinstance(s, str) and s for s in sources)
        ):
            raise RuntimeError("Invalid usage-sources.json")
        ids = []
        for source in sources:
            matches = [r for r in reports if r["sourceId"] == source]
            if not matches:
                ids.append(source)
                usage[source] = {"status": "unavailable", "stale": True}
            for entry in matches:
                key = entry["id"]
                ids.append(key)
                report = entry["report"]
                usage[key] = dict(
                    status=report["status"],
                    windows=report.get("windows", []),
                    stale=_stale(entry),
                    fetchedAt=entry.get("fetchedAt"),
                )
        profile["usageReportIds"] = ids
    return dict(
        profiles=profiles,
        usage=usage,
        unavailableProviders=sorted({p["provider"] for p in profiles} - providers),
    )


def _workspaces(*, include_background=False):
    rows = _cli("workspace", "ls", *(["--background"] if include_background else ()))
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise RuntimeError("Malformed workspace inventory")
    return {
        "workspaces": [
            {k: row[k] for k in ("workspaceId", "cwd", "background", "archivedAt", "archived") if k in row}
            for row in rows
        ]
    }


def _workspace_cwd(workspace):
    matches = [w for w in _workspaces()["workspaces"] if w.get("workspaceId") == workspace]
    if (
        len(matches) != 1
        or matches[0].get("archivedAt")
        or matches[0].get("archived") is True
        or matches[0].get("background") is True
    ):
        raise RuntimeError("Workspace unavailable")
    cwd = matches[0].get("cwd")
    if not isinstance(cwd, str) or not cwd.strip():
        raise RuntimeError("Workspace unavailable")
    return cwd


def _agents(workspace):
    agents = []
    for row in _cli("ls", "--global", "--background"):
        if workspace and row["workspaceId"] != workspace:
            continue
        agents.append(
            dict(
                agentId=row["id"],
                title=row["name"],
                status=row["status"],
                workspaceId=row["workspaceId"],
                labels=row.get("labels") or {},
                provider=row["provider"],
                cwd=row["cwd"],
                archivedAt=row.get("archivedAt"),
                waitingOn=row.get("waitingOn"),
                lastUserMessageAt=row.get("lastUserMessageAt", "unknown"),
            )
        )
    return {"agents": agents}


def call(name, **args):
    try:
        return _call(name, **args)
    except (KeyError, IndexError, TypeError, AttributeError, ValueError, OSError):
        raise RuntimeError("Malformed Paseo configuration or response") from None


def _call(name, **args):
    if name == "sync_model":
        return _client(_cli("status"), {"syncModel": args})
    if name == "profile_settings":
        return _client(_cli("status"))["profiles"]
    if name in ("subscriptions", "is_subscribed"):
        status = _cli("status")
        if not status.get("localDaemon") or not status.get("serverId"):
            raise RuntimeError("Subscription verification requires a local daemon")
        # No CLI subscription listing in 0.22. Read only the exact local edge.
        db = Path(status["home"]) / "paseo.db"
        try:
            con = sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=2)
            try:
                if name == "subscriptions":
                    return [
                        row[0]
                        for row in con.execute(
                            "SELECT target_agent_id FROM agent_subscriptions "
                            "WHERE subscriber_agent_id=? "
                            "AND (target_server_id IS NULL OR target_server_id=?)",
                            (args["caller"], status["serverId"]),
                        )
                    ]
                return (
                    con.execute(
                        "SELECT 1 FROM agent_subscriptions WHERE subscriber_agent_id=? "
                        "AND target_agent_id=? "
                        "AND (target_server_id IS NULL OR target_server_id=?)",
                        (args["caller"], args["agent"], status["serverId"]),
                    ).fetchone()
                    is not None
                )
            finally:
                con.close()
        except sqlite3.Error:
            raise RuntimeError(
                "Cannot verify durable subscription. Check local Paseo >=0.22"
            ) from None
    if name == "list_profiles":
        status = _cli("status")
        try:
            reports = _cli("usage", "--refresh")
        except RuntimeError:
            reports = [dict(row, stale=True) for row in _cli("usage")]
        return _profiles(status, _client(status)["profiles"], reports)
    if name == "list_workspaces":
        return _workspaces(include_background=bool(args.get("includeBackground")))
    if name == "list_agents":
        return _agents(args.get("workspaceId"))
    if name == "get_agent_status":
        row = _cli("inspect", args["agentId"])
        return dict(
            status=row["Status"],
            snapshot=dict(
                id=row["Id"],
                model=row["Model"],
                provider=row["Provider"],
                cwd=row["Cwd"],
                thinkingOptionId=row.get("Thinking"),
                status=row["Status"],
                permissions=row.get("PendingPermissions"),
                parentAgentId=row.get("ParentAgentId"),
                workspaceId=row.get("WorkspaceId"),
                archived=bool(row.get("Archived") or row.get("ArchivedAt")),
            ),
        )
    if name == "create_agent":
        if "initialPrompt" in args:
            raise ValueError("create must not deliver a task")
        env_caller = os.getenv("PASEO_AGENT_ID")
        caller = args.get("callerAgentId")
        if env_caller:
            if not isinstance(env_caller, str) or not UUID_RE.fullmatch(env_caller):
                raise ValueError("invalid PASEO_AGENT_ID")
            if caller is not None and caller != env_caller:
                raise ValueError("callerAgentId mismatch")
            caller = env_caller
        elif not isinstance(caller, str) or not UUID_RE.fullmatch(caller):
            raise ValueError("invalid callerAgentId")
        workspace = args["workspaceId"]
        cwd = _workspace_cwd(workspace)
        provider, model = args["provider"].split("/", 1)
        request = dict(
            provider=provider,
            model=model,
            workspaceId=workspace,
            cwd=cwd,
            title=args["title"],
            labels=args.get("labels", {}),
            callerAgentId=caller,
        )
        for key in ("modeId", "thinkingOptionId", "features", "systemPrompt"):
            if key in args.get("settings", {}):
                request["providerOptions" if key == "features" else key] = args["settings"][key]
        request["idempotencyKey"] = request["labels"][REQUEST]
        return _client(_cli("status"), request)
    if name == "send_agent_prompt":
        return _send(args)
    raise RuntimeError("Unsupported Paseo operation")


def _send(args):
    with tempfile.NamedTemporaryFile("w", encoding="utf8") as f:
        f.write(args["prompt"])
        f.flush()
        result = _cli(
            "send",
            args["agentId"],
            "--prompt-file",
            f.name,
            "--behavior",
            args.get("activeTurnBehavior", "queue"),
            "--no-wait",
        )
        if result.get("agentId") != args["agentId"] or result.get("status") not in ("sent", "queued"):
            raise RuntimeError("Unverified Paseo send acknowledgement")
        return dict(success=True, deliveryStatus=result["status"])
