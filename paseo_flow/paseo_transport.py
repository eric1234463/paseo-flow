"""Local Paseo CLI transport. Keep prompt bodies and daemon output off stdout."""

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import datetime
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import tempfile
import time

from .discovery import NOTE_PREFIX, sources_for
from .router import DEFAULT_ACTIVE_TURN_BEHAVIOR, REQUEST, UUID_RE, MutationExpired, config_dir

HERE = Path(__file__).resolve().parent
# Keep existing positional cli_fn wrappers compatible without mutating os.environ.
_SEND_CALLER: ContextVar[str | None] = ContextVar("paseo_send_caller", default=None)
_EXEC_ENV: ContextVar[dict | None] = ContextVar("paseo_exec_env", default=None)
_EXEC_ORIGIN: ContextVar[tuple[int, int] | None] = ContextVar("paseo_exec_origin", default=None)


@contextmanager
def scoped_environment(env, *, origin):
    """Use a fixed subprocess environment for an in-process entry point."""
    token = _EXEC_ENV.set(dict(env))
    origin_token = _EXEC_ORIGIN.set(origin)
    try:
        yield
    finally:
        _EXEC_ORIGIN.reset(origin_token)
        _EXEC_ENV.reset(token)


@dataclass(frozen=True)
class TransportConfig:
    note_prefix: str = NOTE_PREFIX
    request_label: str = REQUEST
    client_id_prefix: str = "paseo-flow-"
    bindings_path: object = None
    missing_bindings_default: bool = True
    resume_check_op: str | None = None
    cli_fn: object = None
    client_fn: object = None


DEFAULT_TRANSPORT = TransportConfig()


def _load_usage_sources(config=None):
    cfg = config or DEFAULT_TRANSPORT
    path = cfg.bindings_path() if cfg.bindings_path is not None else config_dir() / "usage-sources.json"
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        if cfg.missing_bindings_default:
            return {}
        raise
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise RuntimeError("Invalid usage-sources.json")
    return data


def _run(argv, data=None, *, env=None):
    try:
        completed = subprocess.run(
            argv,
            input=data or "",
            capture_output=True,
            text=True,
            timeout=40,
            check=True,
            env=_EXEC_ENV.get() if env is None else env,
        )
        return json.loads(completed.stdout)
    except (OSError, ValueError, subprocess.SubprocessError):
        # Never retry ambiguous writes or return raw errors containing task data.
        raise RuntimeError("Paseo command failed or returned an uncertain result") from None


def _caller_id(requested, inherited, *, required=False):
    if inherited:
        if not UUID_RE.fullmatch(inherited):
            raise ValueError("invalid PASEO_AGENT_ID")
        if requested is not None and requested != inherited:
            raise ValueError("callerAgentId mismatch")
        return inherited
    if requested is None and not required:
        return None
    if not isinstance(requested, str) or not UUID_RE.fullmatch(requested):
        raise ValueError("invalid callerAgentId")
    return requested


def _cli(*args):
    argv = ["paseo", *args, "--json"]
    caller = _SEND_CALLER.get()
    if args[:1] == ("send",) and caller is not None:
        env = dict(_EXEC_ENV.get() or os.environ)
        env["PASEO_AGENT_ID"] = _caller_id(caller, env.get("PASEO_AGENT_ID"), required=True)
        return _run(argv, env=env)
    return _run(argv)


def _client(status, request=None, *, client_id_prefix="paseo-flow-"):
    # The native run command cannot carry systemPrompt or provider features.
    env = _EXEC_ENV.get()
    binary = shutil.which("paseo", path=env["PATH"]) if env is not None else shutil.which("paseo")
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
    payload = dict(serverId=status["serverId"], home=status["home"], request=request)
    if client_id_prefix != "paseo-flow-":
        payload["clientIdPrefix"] = client_id_prefix
    return _run(
        [
            "env",
            "ELECTRON_RUN_AS_NODE=1",
            str(helper),
            str(HERE / "paseo_client.cjs"),
            str(packages),
        ],
        json.dumps(payload),
    )


def _stale(entry):
    try:
        fetched = datetime.datetime.fromisoformat(entry["fetchedAt"].replace("Z", "+00:00"))
        age = (datetime.datetime.now(datetime.timezone.utc) - fetched).total_seconds()
        return bool(entry.get("stale")) or not -60 <= age < 1200
    except (KeyError, TypeError, ValueError, AttributeError):
        return True


def _profiles(status, profiles, reports, *, config=None):
    cfg = config or DEFAULT_TRANSPORT
    bindings = _load_usage_sources(cfg)
    providers = {p["provider"] for p in status["providers"] if p["available"]}
    live_sources = {entry["sourceId"] for entry in reports}
    usage = {}
    for profile in profiles:
        provider = profile["provider"]
        sources = sources_for(profile, bindings, live_sources, note_prefix=cfg.note_prefix)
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


def _workspaces(*, include_background=False, cli_fn=None):
    run_cli = cli_fn or _cli
    rows = run_cli("workspace", "ls", *(["--background"] if include_background else ()))
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise RuntimeError("Malformed workspace inventory")
    return {
        "workspaces": [
            {k: row[k] for k in ("workspaceId", "cwd", "background", "archivedAt", "archived") if k in row}
            for row in rows
        ]
    }


def _workspace_cwd(workspace, *, cli_fn=None):
    matches = [w for w in _workspaces(cli_fn=cli_fn)["workspaces"] if w.get("workspaceId") == workspace]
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


def _agents(workspace, *, cli_fn=None):
    run_cli = cli_fn or _cli
    agents = []
    for row in run_cli("ls", "--global", "--background"):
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


def call(name, *, config=None, **args):
    try:
        return _call(name, config=config, **args)
    except (KeyError, IndexError, TypeError, AttributeError, ValueError, OSError):
        raise RuntimeError("Malformed Paseo configuration or response") from None


def _call(name, *, config=None, **args):
    cfg = config or DEFAULT_TRANSPORT
    run_cli = cfg.cli_fn or _cli

    def run_client(status, request=None):
        if cfg.client_fn is not None:
            return cfg.client_fn(status, request)
        return _client(status, request, client_id_prefix=cfg.client_id_prefix)

    def check_deadline():
        if time.time() * 1000 >= deadline:
            raise MutationExpired("lookup or delivered turn grant expired before mutation")

    def mutate(request):
        if deadline is not None:
            check_deadline()
        status = run_cli("status")
        origin = _EXEC_ORIGIN.get()
        if origin is not None:
            worker_pid, daemon_pid = origin
            if status.get("workerPid") != worker_pid:
                raise RuntimeError("Local Paseo worker changed before mutation")
            request = {**request, "expectedDaemonPid": daemon_pid}
        if deadline is not None:
            check_deadline()
            request = {**request, "mutationDeadlineMs": deadline}
        result = run_client(status, request)
        if (deadline is not None and isinstance(result, dict) and len(result) == 1
                and result.get("mutationExpired") is True):
            raise MutationExpired("lookup or delivered turn grant expired before mutation")
        return result

    deadline = None
    if "mutationDeadlineMs" in args:
        deadline = args.pop("mutationDeadlineMs")
        if (name not in {"create_agent", "sync_model", "send_agent_prompt"}
                or type(deadline) is not int or not 0 < deadline <= 2**53 - 1):
            raise ValueError("invalid local mutation deadline")
        check_deadline()
    if cfg.resume_check_op and name == cfg.resume_check_op:
        return run_client(run_cli("status"), {"resumeCheck": args})
    if name == "verify_delivered_turn":
        status = run_cli("status")
        invocation = args.get("invocation")
        if invocation is not None and status.get("workerPid") != invocation["workerPid"]:
            return None
        return run_client(status, {"verifyDeliveredTurn": args})
    if name == "sync_model":
        return mutate({"syncModel": args})
    if name == "profile_settings":
        return run_client(run_cli("status"))["profiles"]
    if name in ("subscriptions", "is_subscribed"):
        status = run_cli("status")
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
        status = run_cli("status")
        try:
            reports = run_cli("usage", "--refresh")
        except RuntimeError:
            reports = [dict(row, stale=True) for row in run_cli("usage")]
        return _profiles(status, run_client(status)["profiles"], reports, config=cfg)
    if name == "list_workspaces":
        return _workspaces(include_background=bool(args.get("includeBackground")), cli_fn=run_cli)
    if name == "list_agents":
        return _agents(args.get("workspaceId"), cli_fn=run_cli)
    if name == "get_agent_status":
        row = run_cli("inspect", args["agentId"])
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
        caller = _caller_id(args.get("callerAgentId"), os.getenv("PASEO_AGENT_ID"), required=True)
        workspace = args["workspaceId"]
        cwd = _workspace_cwd(workspace, cli_fn=run_cli)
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
        request["idempotencyKey"] = request["labels"][cfg.request_label]
        return mutate(request)
    if name == "send_agent_prompt":
        if deadline is not None:
            agent = args["agentId"]
            caller = _caller_id(args.get("callerAgentId"), os.getenv("PASEO_AGENT_ID"), required=True)
            behavior = args.get("activeTurnBehavior", DEFAULT_ACTIVE_TURN_BEHAVIOR)
            if not isinstance(agent, str) or not UUID_RE.fullmatch(agent) or behavior not in {"steer", "queue"}:
                raise ValueError("invalid turn-bound prompt target or behavior")
            request = dict(agentId=agent, callerAgentId=caller, prompt=args["prompt"], activeTurnBehavior=behavior)
            if "messageId" in args:
                message_id = args["messageId"]
                if not isinstance(message_id, str) or not UUID_RE.fullmatch(message_id):
                    raise ValueError("invalid turn-bound message identity")
                request["messageId"] = message_id
            result = mutate({"sendPrompt": request})
            if (not isinstance(result, dict) or result.get("agentId") != agent
                    or result.get("success") is not True or result.get("deliveryStatus") not in {"sent", "queued"}):
                raise RuntimeError("Unverified Paseo send acknowledgement")
            return {"success": True, "deliveryStatus": result["deliveryStatus"]}
        return _send(args, cli_fn=run_cli)
    raise RuntimeError("Unsupported Paseo operation")


def _send(args, *, cli_fn=None):
    run_cli = cli_fn or _cli
    caller = _caller_id(args.get("callerAgentId"), os.getenv("PASEO_AGENT_ID"))
    with tempfile.NamedTemporaryFile("w", encoding="utf8") as f:
        f.write(args["prompt"])
        f.flush()
        token = _SEND_CALLER.set(caller)
        try:
            result = run_cli(
                "send",
                args["agentId"],
                "--prompt-file",
                f.name,
                "--behavior",
                args.get("activeTurnBehavior", DEFAULT_ACTIVE_TURN_BEHAVIOR),
                "--no-wait",
            )
        finally:
            _SEND_CALLER.reset(token)
        if (
            not isinstance(result, dict)
            or result.get("agentId") != args["agentId"]
            or result.get("status") not in ("sent", "queued")
        ):
            raise RuntimeError("Unverified Paseo send acknowledgement")
        return dict(success=True, deliveryStatus=result["status"])
