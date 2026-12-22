"""Extension-seam tests proving custom policies do not contaminate public defaults."""

import datetime
from dataclasses import replace
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from paseo_flow import cli, collab, discovery, ops, paseo_transport, router


class ExtensionSeamTests(unittest.TestCase):
    def test_in_memory_dispatch_rejects_invalid_prompts_before_opening_routing_state(self):
        args = cli.parser().parse_args(["dispatch", "reader", "--workspace", "ws", "--task", "test"])
        for value in ("", "  \n", "with\x00NUL", "\ud800", "x" * 256_001, 42):
            with self.subTest(size=len(value) if isinstance(value, str) else None), tempfile.TemporaryDirectory() as tmp:
                directory = Path(tmp) / "cache"
                result, code = router.entry(args, directory, cli.private_directory, delegated_prompt=value)
                self.assertEqual(code, 1)
                self.assertEqual(result, {
                    "ok": False, "reason": "expected a nonempty UTF-8 prompt of at most 256000 characters",
                })
                self.assertFalse(directory.exists())

    def test_in_memory_dispatch_rejects_prompt_file_overrides_at_entry(self):
        policy = replace(router.DEFAULT_POLICY, turn_bound_roles=frozenset({"reader"}),
                         delegated_mcp=("fixture", "dispatch"))
        for flag in ("--prompt-file", "--full-prompt-file"):
            with self.subTest(flag=flag), tempfile.TemporaryDirectory() as tmp:
                args = cli.parser().parse_args([
                    "dispatch", "reader", "--workspace", "ws", "--task", "test", "--await-notify",
                    flag, str(Path(tmp) / "unused.md"),
                ])
                directory = Path(tmp) / "cache"
                with patch.dict(os.environ, {"PASEO_AGENT_ID": "00000000-0000-4000-8000-000000000001"}, clear=True):
                    result, code = router.entry(args, directory, cli.private_directory,
                                                policy=policy, delegated_prompt="Synthetic fixture",
                                                delegated_origin=(100, 200))
                self.assertEqual(code, 1)
                self.assertFalse(result["ok"])
                self.assertFalse(directory.exists())

    def test_in_memory_dispatch_has_no_identity_only_entry(self):
        policy = replace(router.DEFAULT_POLICY, turn_bound_roles=frozenset({"reader"}),
                         delegated_mcp=("fixture", "dispatch"))
        args = cli.parser().parse_args([
            "dispatch", "reader", "--workspace", "ws", "--task", "test", "--await-notify",
        ])
        env = {"PASEO_AGENT_ID": "00000000-0000-4000-8000-000000000001", "DASH_FLOW_READER_MCP": "1"}
        with (tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, env, clear=True),
              patch.object(router, "_home_journals", side_effect=AssertionError("routing started"))):
            for prompt, origin in (("Synthetic fixture", None), ("Synthetic fixture", "invalid"),
                                   ("Synthetic fixture", (100, 100)), (None, (100, 200))):
                with self.subTest(prompt=prompt, origin=origin):
                    directory = Path(tmp) / "cache"
                    result, code = router.entry(args, directory, cli.private_directory, policy=policy,
                                                delegated_prompt=prompt, delegated_origin=origin)
                    self.assertEqual((result["ok"], code), (False, 1))
                    self.assertFalse(directory.exists())

    def test_read_lookup_commands_and_grant_flag_require_opt_in(self):
        lookup_args = ("collab", "lookup-status", "--workspace", "ws")
        dispatch_args = ("dispatch", "reader", "--workspace", "ws", "--task", "task", "--grant", "token")
        for args in (lookup_args, dispatch_args):
            with self.assertRaises(ValueError):
                cli.parser().parse_args(args)

        parser = cli.Parser(allow_abbrev=False)
        policy = replace(router.DEFAULT_POLICY, lookup_scope_fn=lambda value: value,
                         turn_bound_roles=frozenset({"reader"}))
        router.add_commands(parser.add_subparsers(dest="command", required=True), policy=policy)
        self.assertEqual(parser.parse_args(lookup_args).collab_action, "lookup-status")
        self.assertEqual(parser.parse_args(dispatch_args).grant, "token")

    def test_bound_role_grant_requires_latest_live_receipt(self):
        token = "b" * 32
        record = {"agent": "worker", "workspace": "ws", "root": "root", "taskKey": "key", "labels": {
            router.SCOPE: "scope", router.PROFILE: "profile",
        }}
        grant = {"messageId": "00000000-0000-4000-8000-000000000001",
                 "tokenHash": router.digest(token), "roles": ["reader"], "at": 100}
        completed = {"r1": {"agent": "worker", "deliveryStatus": "queued", "turnGrant": grant}}
        state = {"tasks": {"key": {"frames": {"scope": {"completed": completed}}}}}
        marker = {"epoch": "e1", "seq": 1, "turnId": "turn-1"}
        confirmation = marker
        instance = router.Router(lambda _op, **_kw: confirmation, state, None, now=101)

        def verify(supplied=token, role="reader"):
            collab.verify_turn_grant(instance, record, token=supplied, role=role)

        binding = router.digest(grant["messageId"], marker["epoch"], marker["seq"], marker["turnId"])
        self.assertEqual(collab.verify_turn_grant(instance, record, token=token, role="reader"), (100, binding))
        for opts in ({"supplied": None}, {"supplied": "a" * 32}, {"role": "reviewer"}):
            with self.assertRaises(router.Blocked):
                verify(**opts)
        confirmation = None
        with self.assertRaises(router.Blocked):
            verify()
        confirmation = marker

        def slow_confirmation(_op, **_kw):
            instance.now = grant["at"] + router.TTL
            return confirmation

        instance.call = slow_confirmation
        with self.assertRaisesRegex(router.Blocked, "expired"):
            verify()
        instance.now = 101
        instance.call = lambda _op, **_kw: confirmation
        completed["r2"] = {"agent": "worker", "deliveryStatus": "queued"}
        with self.assertRaises(router.Blocked):
            verify()

    def test_custom_policy_and_note_prefix_leave_defaults_unchanged(self):
        before_scope = router.SCOPE
        before_routes = dict(router.DEFAULT_ROUTES)
        before_prefix = discovery.NOTE_PREFIX

        profile = {"provider": "p", "model": "m", "notes": "custom-flow: role=helper priority=5"}
        self.assertEqual(discovery.parse_notes(profile), {})
        self.assertEqual(
            discovery.parse_notes(profile, prefix="custom-flow:"),
            {"role": "helper", "priority": "5"},
        )

        custom_routes = {**router.DEFAULT_ROUTES, "helper": ("Reader", "Fallback Reader")}
        policy = router.Policy(
            routes=custom_routes,
            reader_roles=frozenset({"reader", "Explore", "helper"}),
            review_roles=router.DEFAULT_POLICY.review_roles,
            reviewer_roles=router.DEFAULT_POLICY.reviewer_roles,
            delegating_implementers=router.DEFAULT_POLICY.delegating_implementers,
            subdelegation_roles=router.DEFAULT_POLICY.subdelegation_roles,
            label_prefix="custom-flow-",
            scope_label="custom-flow-scope",
            profile_label="custom-flow-profile",
            request_label="custom-flow-request",
            note_prefix="custom-flow:",
            title_prefix="custom-flow",
        )
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        prompt = root / "prompt.md"
        prompt.write_text("Custom brief", encoding="utf-8")
        caller = "00000000-0000-4000-8000-000000000001"
        agents = {
            caller: dict(agentId=caller, workspaceId="ws", status="idle", labels={}, model="m")
        }
        calls = []

        def fake(tool, **args):
            calls.append((tool, args))
            if tool == "list_profiles":
                return dict(
                    profiles=[
                        dict(
                            name="Reader",
                            provider="p",
                            model="m",
                            available=True,
                            usageReportIds=[],
                            notes="custom-flow: role=helper priority=10",
                        )
                    ],
                    usage={},
                )
            if tool == "list_agents":
                return {"agents": list(agents.values())}
            if tool == "get_agent_status":
                a = agents[args["agentId"]]
                return dict(
                    status=a["status"],
                    snapshot=dict(id=a["agentId"], model=a["model"], parentAgentId=a.get("parentAgentId")),
                )
            if tool == "create_agent":
                aid = "custom-child-1"
                agents[aid] = dict(
                    agentId=aid,
                    workspaceId=args["workspaceId"],
                    status="idle",
                    labels=args["labels"],
                    model="m",
                    parentAgentId=args["callerAgentId"],
                )
                return {"agentId": aid}
            if tool == "send_agent_prompt":
                return {"success": True, "deliveryStatus": "queued"}
            raise AssertionError(tool)

        commands = cli.Parser(prog="custom-flow").add_subparsers(dest="command", required=True)
        router.add_commands(commands, policy=policy)
        parser_args = commands.choices["dispatch"].parse_args(
            ["helper", "--session", caller, "--workspace", "ws", "--task", "t1", "--prompt-file", str(prompt)]
        )
        parser_args.command = "dispatch"
        state = {}
        with patch.object(router, "CONFIG_DIR", root), patch.dict(os.environ, {}, clear=True):
            out = router.Router(fake, state, lambda: None, 1000, policy=policy).run(parser_args)
        self.assertEqual(out["action"], "create")
        create_call = next(args for tool, args in calls if tool == "create_agent")
        self.assertEqual(create_call["title"], "custom-flow helper")
        self.assertIn("custom-flow-scope", create_call["labels"])
        self.assertNotIn("paseo-flow-scope", create_call["labels"])

        self.assertEqual(router.SCOPE, before_scope)
        self.assertEqual(router.DEFAULT_ROUTES, before_routes)
        self.assertEqual(discovery.NOTE_PREFIX, before_prefix)
        self.assertNotIn("helper", router.DEFAULT_ROUTES)

    def test_transport_resume_check_opt_in_only(self):
        with self.assertRaisesRegex(RuntimeError, "Unsupported Paseo operation"):
            paseo_transport.call("custom_resume", agentId="a1")

        seen = {}

        def fake_client(status, request=None):
            seen["request"] = request
            return True

        cfg = paseo_transport.TransportConfig(
            resume_check_op="custom_resume",
            client_id_prefix="custom-flow-",
            cli_fn=lambda *a: {"serverId": "srv", "home": "/tmp", "localDaemon": True},
            client_fn=fake_client,
        )
        self.assertTrue(
            paseo_transport.call(
                "custom_resume",
                config=cfg,
                agentId="a1",
                caller="c1",
                workspace="ws",
                labels={"k": "v"},
            )
        )
        self.assertEqual(
            seen["request"],
            {"resumeCheck": {"agentId": "a1", "caller": "c1", "workspace": "ws", "labels": {"k": "v"}}},
        )

    def test_ops_extra_command_and_doctor_extension_leave_defaults_unchanged(self):
        caller = "00000000-0000-4000-8000-000000000001"

        class FakeRouter:
            state = {}

            def resolve_caller(self, args):
                return caller, []

            def call(self, name, **kw):
                return []

        class Ext:
            def prepare(self, args, c):
                return {"items": []}

            def observe(self, st, aid, a, labels, info, snap, edges):
                return False

            def finalize(self, st):
                return {"customField": st["items"]}

        args = cli.parser().parse_args(["doctor", "--session", caller, "--workspace", "ws"])
        plain = ops.run(FakeRouter(), args)
        self.assertNotIn("customField", plain)
        extended = ops.run(FakeRouter(), args, doctor_extension=Ext())
        self.assertEqual(extended["customField"], [])
        handled = ops.run(
            FakeRouter(),
            args,
            extra_command_handler=lambda a: {"customOp": True},
        )
        self.assertEqual(handled, {"customOp": True})

    def test_paseo_client_cjs_prefix_and_resume_check(self):
        if shutil.which("node") is None:
            self.skipTest("node unavailable")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            node_dir = root / "client" / "dist" / "node"
            srv_dir = root / "server" / "dist" / "server" / "server"
            node_dir.mkdir(parents=True)
            srv_dir.mkdir(parents=True)
            (srv_dir / "daemon-instance.js").write_text(
                "exports.readDaemonInstance = async () => ({serverId:'srv', uid:process.getuid(), ownerEndpoint:'/tmp/sock'});\n",
                encoding="utf-8",
            )
            (srv_dir / "owner-ipc.js").write_text(
                "exports.isUnixOwnerEndpoint = () => true;\n",
                encoding="utf-8",
            )
            (node_dir / "index.js").write_text(
                """exports.createHostClient = (host, opts) => ({
  connect: async () => {},
  close: async () => {},
  fetchAgent: async (id) => ({agent: {
    id, workspaceId: 'ws', status: 'closed', provider: 'pi',
    waitingOn: 0, pendingPermissions: [],
    labels: {'paseo.parent-agent-id': 'caller-1', 'paseo.parent-server-id': 'srv', 'x-scope': 's1'},
    persistence: {provider: 'pi', sessionId: 'sess-1', nativeHandle: 'h1'},
  }}),
  getDaemonConfig: async () => ({config: {agentProfiles: [{name: opts.clientId}]}}),
});
""",
                encoding="utf-8",
            )
            script = Path(paseo_transport.HERE) / "paseo_client.cjs"

            def run_node(payload):
                proc = subprocess.run(
                    ["node", str(script), str(root)],
                    input=json.dumps(payload),
                    capture_output=True,
                    text=True,
                    check=True,
                )
                return json.loads(proc.stdout)

            res_custom = run_node({"home": str(root), "serverId": "srv", "clientIdPrefix": "custom-flow-"})
            self.assertTrue(res_custom["profiles"][0]["name"].startswith("custom-flow-"))
            res_invalid = run_node({"home": str(root), "serverId": "srv", "clientIdPrefix": "../bad"})
            self.assertTrue(res_invalid["profiles"][0]["name"].startswith("paseo-flow-"))
            res_resume = run_node(
                {
                    "home": str(root),
                    "serverId": "srv",
                    "request": {
                        "resumeCheck": {
                            "agentId": "a1",
                            "caller": "caller-1",
                            "workspace": "ws",
                            "labels": {"x-scope": "s1"},
                        }
                    },
                }
            )
            self.assertIs(res_resume, True)

    def test_default_turn_guard_and_syncable_honor_policy_roles(self):
        policy = router.Policy(
            routes={
                **router.DEFAULT_ROUTES,
                "helper": ("Reader", "Fallback Reader"),
                "custom-impl": ("Implementer", "Fallback Implementer"),
            },
            reader_roles=frozenset({"reader", "helper"}),
            review_roles=router.DEFAULT_POLICY.review_roles,
            reviewer_roles=router.DEFAULT_POLICY.reviewer_roles,
            delegating_implementers=frozenset({"custom-impl"}),
            subdelegation_roles=frozenset({"helper"}),
            title_prefix="custom-flow",
        )
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        prompt = root / "prompt.md"
        prompt.write_text("Brief body", encoding="utf-8")
        caller = "00000000-0000-4000-8000-000000000001"
        agents = {
            caller: dict(agentId=caller, workspaceId="ws", status="idle", labels={}, model="m")
        }
        sent = []
        launches = []

        def fake(tool, **args):
            if tool == "list_profiles":
                return dict(
                    profiles=[
                        dict(name="Reader", provider="p", model="m", available=True, usageReportIds=[]),
                        dict(name="Implementer", provider="p", model="m", available=True, usageReportIds=[]),
                    ],
                    usage={},
                )
            if tool == "list_agents":
                return {"agents": list(agents.values())}
            if tool == "get_agent_status":
                a = agents[args["agentId"]]
                return dict(
                    status=a["status"],
                    snapshot=dict(id=a["agentId"], model=a["model"], parentAgentId=a.get("parentAgentId")),
                )
            if tool == "create_agent":
                launches.append(args["settings"]["systemPrompt"])
                aid = f"c-{len(agents)}"
                agents[aid] = dict(
                    agentId=aid,
                    workspaceId=args["workspaceId"],
                    status="idle",
                    labels=args["labels"],
                    model="m",
                    parentAgentId=args["callerAgentId"],
                )
                return {"agentId": aid}
            if tool == "send_agent_prompt":
                sent.append(args["prompt"])
                return {"success": True, "deliveryStatus": "queued"}
            raise AssertionError(tool)

        commands = cli.Parser(prog="custom-flow").add_subparsers(dest="command", required=True)
        router.add_commands(commands, policy=policy)
        state = {}
        with patch.object(router, "CONFIG_DIR", root), patch.dict(os.environ, {}, clear=True):
            h_dry = commands.choices["dispatch"].parse_args(
                ["helper", "--session", caller, "--workspace", "ws", "--task", "t1", "--prompt-file", str(prompt), "--dry-run"]
            )
            h_dry.command = "dispatch"
            preview = router.Router(fake, state, lambda: None, 1000, policy=policy).run(h_dry)
            self.assertIn(router.READ_ONLY, preview["turnGuard"])
            self.assertIn("Return at most 8 lines", preview["turnGuard"])

            h_real = commands.choices["dispatch"].parse_args(
                ["helper", "--session", caller, "--workspace", "ws", "--task", "t1", "--prompt-file", str(prompt)]
            )
            h_real.command = "dispatch"
            router.Router(fake, state, lambda: None, 1000, policy=policy).run(h_real)
            self.assertIn(router.READ_ONLY, launches[-1])
            self.assertIn("Return at most 8 lines", launches[-1])
            self.assertEqual(sent[-1], "Brief body")

            self.assertTrue(ops.syncable("helper", "Reader", policy=policy))
            self.assertFalse(ops.syncable("Explore", "Reader", policy=policy))

            i_dry = commands.choices["dispatch"].parse_args(
                ["custom-impl", "--session", caller, "--workspace", "ws", "--task", "t2", "--prompt-file", str(prompt), "--dry-run"]
            )
            i_dry.command = "dispatch"
            i_preview = router.Router(fake, state, lambda: None, 1000, policy=policy).run(i_dry)
            self.assertNotIn(router.LEAF, i_preview["turnGuard"])
            self.assertIn("custom-flow dispatch", i_preview["turnGuard"])
            self.assertIn("custom-flow recover", i_preview["turnGuard"])
            self.assertIn("Allowed sub-roles: helper only", i_preview["turnGuard"])

            i_real = commands.choices["dispatch"].parse_args(
                ["custom-impl", "--session", caller, "--workspace", "ws", "--task", "t2", "--prompt-file", str(prompt)]
            )
            i_real.command = "dispatch"
            router.Router(fake, state, lambda: None, 1000, policy=policy).run(i_real)
            self.assertEqual(sent[-1].splitlines()[0], "Brief body")
            self.assertIn(router.IMPLEMENTER_REPORTING_POLICY, launches[-1])
            self.assertNotIn(router.IMPLEMENTER_REPORTING_POLICY, sent[-1])
            self.assertNotIn(router.LEAF, sent[-1])
            self.assertIn("Allowed sub-roles: helper only", sent[-1])
            self.assertIn("custom-flow dispatch", launches[-1])
            self.assertNotIn("custom-flow dispatch", sent[-1])

    def test_entry_derives_transport_config_from_policy(self):
        now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z")
        fresh_usage = [{"sourceId": "p", "id": "p", "fetchedAt": now_iso, "stale": False, "report": {"status": "available", "windows": [{"id": "w", "usedPct": 1}]}}]
        closed_labels = {}

        resident_permission = "Use read-only tools for this turn."

        def split_guard(role, review, **context):
            if role == "singleton":
                return router.LEAF, resident_permission
            return router.guard_parts(role, review, **context)

        resident = router.ResidentPolicy(
            roles=frozenset({"singleton"}),
            scope_role="singleton",
            profile_name="Singleton",
            normalize_task=lambda t: t,
            reject_non_resident_task=lambda t: None,
            find_candidate=lambda args, caller, agents, frame, scope, excluded=(): (
                next((a for a in agents if a["agentId"] == child and a.get("status") == "closed"), None)
            ),
            lock_name=lambda c, w, t: "singleton.lock",
            resume_check_op="custom_resume",
            turn_prompt=lambda role: (f"Follow the {role} turn instructions.", None),
        )
        policy = router.Policy(
            routes={**router.DEFAULT_ROUTES, "singleton": ("Singleton",)},
            reader_roles=router.DEFAULT_POLICY.reader_roles,
            review_roles=router.DEFAULT_POLICY.review_roles,
            reviewer_roles=router.DEFAULT_POLICY.reviewer_roles,
            delegating_implementers=router.DEFAULT_POLICY.delegating_implementers,
            subdelegation_roles=router.DEFAULT_POLICY.subdelegation_roles,
            label_prefix="custom-flow-",
            scope_label="custom-flow-scope",
            profile_label="custom-flow-profile",
            request_label="custom-flow-request",
            note_prefix="custom-flow:",
            title_prefix="custom-flow",
            resident=resident,
            split_guard_fn=split_guard,
        )
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        cache = root / "cache"
        prompt = root / "prompt.md"
        prompt.write_text("Entry brief", encoding="utf-8")
        caller = "00000000-0000-4000-8000-000000000001"
        child = "00000000-0000-4000-8000-000000000002"
        created = {}
        client_calls = []
        sent_prompts = []

        def fake_cli(*args):
            if args == ("status",):
                return {"localDaemon": True, "serverId": "srv", "home": str(root), "providers": [{"provider": "p", "available": True}]}
            if args[0] == "usage":
                return fresh_usage
            if args[:2] == ("workspace", "ls"):
                return [{"workspaceId": "ws", "cwd": "/repo", "background": False}]
            if args[:1] == ("ls",):
                rows = [{"id": caller, "name": "root", "status": "idle", "workspaceId": "ws", "labels": {}, "provider": "p", "cwd": "/repo"}]
                if closed_labels:
                    rows.append({"id": child, "name": "singleton", "status": "closed", "workspaceId": "ws", "labels": closed_labels, "provider": "p/m", "cwd": "/repo"})
                elif created:
                    rows.append({"id": child, "name": "child", "status": "idle", "workspaceId": "ws", "labels": created["labels"], "provider": "p/m", "cwd": "/repo"})
                return rows
            if args[0] == "inspect":
                if args[1] == caller:
                    return {"Id": caller, "Status": "idle", "Provider": "p", "Model": "m", "Cwd": "/repo"}
                status_val = "closed" if closed_labels else "idle"
                return {"Id": child, "Status": status_val, "Provider": "p", "Model": "m", "Cwd": "/repo", "ParentAgentId": caller, "WorkspaceId": "ws"}
            if args[0] == "send":
                sent_prompts.append(Path(args[args.index("--prompt-file") + 1]).read_text(encoding="utf-8"))
                return {"agentId": args[1], "status": "queued"}
            raise AssertionError(args)

        def fake_client(status, request=None, *, client_id_prefix="paseo-flow-"):
            client_calls.append((client_id_prefix, request))
            if request is None:
                return {
                    "profiles": [
                        {"name": "Custom Reader", "provider": "p", "model": "m", "notes": "custom-flow: role=reader priority=1"},
                        {"name": "Reader", "provider": "p", "model": "m", "notes": "paseo-flow: role=reader priority=1"},
                        {"name": "Wrong Reader", "provider": "p", "model": "m", "notes": "paseo-flow: role=reader priority=0"},
                    ]
                }
            if "resumeCheck" in request:
                return True
            created.update(request)
            return {"agentId": child}

        commands = cli.Parser(prog="custom-flow").add_subparsers(dest="command", required=True)
        router.add_commands(commands, policy=policy)
        args = commands.choices["dispatch"].parse_args(
            ["reader", "--session", caller, "--workspace", "ws", "--task", "t1", "--prompt-file", str(prompt)]
        )
        args.command = "dispatch"
        with patch.object(router, "CONFIG_DIR", root), \
             patch.object(paseo_transport, "_cli", side_effect=fake_cli), \
             patch.object(paseo_transport, "_client", side_effect=fake_client), \
             patch.dict(os.environ, {}, clear=True):
            out, code = router.entry(args, cache, cli.private_directory, policy=policy)
        self.assertEqual(code, 0, out)
        self.assertEqual(out["profile"], "Custom Reader")
        self.assertEqual(created["idempotencyKey"], created["labels"]["custom-flow-request"])
        self.assertTrue(all(prefix == "custom-flow-" for prefix, _ in client_calls))

        # Resume check op derived from policy.resident.resume_check_op works directly through router.entry().
        sess_digest = router.digest(caller, caller)
        task_digest = router.digest("ws", "singleton-t")
        s_scope = router.digest(sess_digest, task_digest, "singleton", None, None)
        closed_labels.update({"custom-flow-scope": s_scope, "custom-flow-profile": "Singleton"})
        s_args = commands.choices["dispatch"].parse_args(
            ["singleton", "--session", caller, "--workspace", "ws", "--task", "singleton-t", "--prompt-file", str(prompt), "--dry-run"]
        )
        s_args.command = "dispatch"
        with patch.object(router, "CONFIG_DIR", root), \
             patch.object(paseo_transport, "_cli", side_effect=fake_cli), \
             patch.object(paseo_transport, "_client", side_effect=fake_client), \
             patch.dict(os.environ, {}, clear=True):
            s_out, s_code = router.entry(s_args, cache, cli.private_directory, policy=policy)
        self.assertEqual(s_code, 0, s_out)
        self.assertTrue(s_out["resumeOnSend"])
        self.assertEqual(
            client_calls[-1],
            ("custom-flow-", {"resumeCheck": {"agentId": child, "caller": caller, "workspace": "ws", "labels": closed_labels}}),
        )
        s_args.dry_run = False
        headline = "TASK-42｜修復過期授權"
        resident_brief = "---\nrevision: 1\n---\nKeep the original frame intact.\n"
        prompt.write_text(f"{headline}\n{resident_brief}", encoding="utf-8")
        with patch.object(router, "CONFIG_DIR", root), \
             patch.object(paseo_transport, "_cli", side_effect=fake_cli), \
             patch.object(paseo_transport, "_client", side_effect=fake_client), \
             patch.dict(os.environ, {}, clear=True):
            sent, code = router.entry(s_args, cache, cli.private_directory, policy=policy)
        self.assertEqual(code, 0, sent)
        self.assertEqual(sent["agent"], child)
        self.assertEqual(
            sent_prompts[-1],
            f"{headline}\n\n{resident_permission}\n\n{router.LEAF}\n\n"
            f"Follow the singleton turn instructions.\n\n{resident_brief}",
        )
        resident_permission = "Write only the specified record for this turn."
        headline = "TASK-42｜更新指定紀錄"
        prompt.write_text(f"{headline}\n{resident_brief}", encoding="utf-8")
        with patch.object(router, "CONFIG_DIR", root), \
             patch.object(paseo_transport, "_cli", side_effect=fake_cli), \
             patch.object(paseo_transport, "_client", side_effect=fake_client), \
             patch.dict(os.environ, {}, clear=True):
            sent, code = router.entry(s_args, cache, cli.private_directory, policy=policy)
        self.assertEqual(code, 0, sent)
        self.assertEqual(sent["agent"], child)
        self.assertEqual(
            sent_prompts[-1],
            f"{headline}\n\n{resident_permission}\n\n{router.LEAF}\n\n"
            f"Follow the singleton turn instructions.\n\n{resident_brief}",
        )

    def test_role_prompt_and_path_callbacks_do_not_split_brain(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        prompt = root / "prompt.md"
        prompt.write_text("Task brief", encoding="utf-8")
        custom_file = root / "custom-explore.md"
        custom_file.write_text("---\nname: Explore\n---\nCustom explore body\n", encoding="utf-8")
        caller = "00000000-0000-4000-8000-000000000001"
        agents = {caller: dict(agentId=caller, workspaceId="ws", status="idle", labels={}, model="m")}

        def fake(tool, **args):
            if tool == "list_profiles":
                return dict(profiles=[dict(name="Reader", provider="p", model="m", available=True, usageReportIds=[])], usage={})
            if tool == "list_agents":
                return {"agents": list(agents.values())}
            if tool == "get_agent_status":
                return dict(status="idle", snapshot=dict(id=caller, model="m", parentAgentId=None))
            raise AssertionError(tool)

        def run_dry(policy):
            args = cli.parser().parse_args(
                ["dispatch", "Explore", "--session", caller, "--workspace", "ws", "--task", "t", "--prompt-file", str(prompt), "--dry-run"]
            )
            with patch.object(router, "CONFIG_DIR", root), patch.dict(os.environ, {}, clear=True):
                return router.Router(fake, {}, lambda: None, 1000, policy=policy).run(args)

        p_fn_only = router.Policy(
            routes=router.DEFAULT_ROUTES,
            reader_roles=frozenset(router.READER_ROLES),
            review_roles=frozenset(router.REVIEWS),
            reviewer_roles=router.REVIEWER_ROLES,
            delegating_implementers=router.DELEGATING_IMPLEMENTERS,
            subdelegation_roles=router.SUBDELEGATION_ROLES,
            role_prompt_fn=lambda role: "Inline body" if role == "Explore" else None,
        )
        out_fn = run_dry(p_fn_only)
        self.assertNotIn("rolePromptPath", out_fn)
        expected_fn_scope = router.digest(
            router.digest(caller, caller), router.digest("ws", "t"), "Explore", None, "Inline body"
        )
        self.assertEqual(out_fn["labels"][router.SCOPE], expected_fn_scope)

        p_path_only = router.Policy(
            routes=router.DEFAULT_ROUTES,
            reader_roles=frozenset(router.READER_ROLES),
            review_roles=frozenset(router.REVIEWS),
            reviewer_roles=router.REVIEWER_ROLES,
            delegating_implementers=router.DELEGATING_IMPLEMENTERS,
            subdelegation_roles=router.SUBDELEGATION_ROLES,
            role_prompt_path_fn=lambda role: custom_file if role == "Explore" else None,
        )
        out_path = run_dry(p_path_only)
        self.assertEqual(out_path["rolePromptPath"], str(custom_file))
        expected_path_scope = router.digest(
            router.digest(caller, caller), router.digest("ws", "t"), "Explore", None, "Custom explore body"
        )
        self.assertEqual(out_path["labels"][router.SCOPE], expected_path_scope)

    def test_paseo_client_cjs_resume_check_fail_closed_cases(self):
        if shutil.which("node") is None:
            self.skipTest("node unavailable")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            node_dir = root / "client" / "dist" / "node"
            srv_dir = root / "server" / "dist" / "server" / "server"
            node_dir.mkdir(parents=True)
            srv_dir.mkdir(parents=True)
            (srv_dir / "daemon-instance.js").write_text(
                "exports.readDaemonInstance = async () => ({serverId:'srv', uid:process.getuid(), ownerEndpoint:'/tmp/sock'});\n",
                encoding="utf-8",
            )
            (srv_dir / "owner-ipc.js").write_text(
                "exports.isUnixOwnerEndpoint = () => true;\n",
                encoding="utf-8",
            )
            (node_dir / "index.js").write_text(
                """exports.createHostClient = () => ({
  connect: async () => {},
  close: async () => {},
  fetchAgent: async id => ({agent: JSON.parse(id === "caller-1" ? process.env.FAKE_PARENT : process.env.FAKE_AGENT)}),
});
""",
                encoding="utf-8",
            )
            script = Path(paseo_transport.HERE) / "paseo_client.cjs"
            base = {
                "id": "a1",
                "workspaceId": "ws",
                "status": "closed",
                "provider": "pi",
                "archivedAt": None,
                "activeTurn": None,
                "waitingOn": 0,
                "pendingPermissions": [],
                "requiresAttention": False,
                "attentionReason": None,
                "labels": {
                    "paseo.parent-agent-id": "caller-1",
                    "paseo.parent-server-id": "srv",
                    "x-scope": "s1",
                },
                "persistence": {"provider": "pi", "sessionId": "sess-1", "nativeHandle": "h1"},
            }
            payload = json.dumps(
                {
                    "home": str(root),
                    "serverId": "srv",
                    "request": {
                        "resumeCheck": {
                            "agentId": "a1",
                            "caller": "caller-1",
                            "workspace": "ws",
                            "labels": {"x-scope": "s1"},
                        }
                    },
                }
            )

            def check(agent_obj, parent=None):
                proc = subprocess.run(
                    ["node", str(script), str(root)],
                    input=payload,
                    env={**os.environ, "FAKE_AGENT": json.dumps(agent_obj), "FAKE_PARENT": json.dumps(parent)},
                    capture_output=True,
                    text=True,
                    check=True,
                )
                return json.loads(proc.stdout)

            self.assertIs(check(base), True)
            self.assertIs(check({**base, "requiresAttention": True, "attentionReason": "finished"}), True)
            local = {**base, "labels": {"paseo.parent-agent-id": "caller-1", "x-scope": "s1"}}
            parent = {"id": "caller-1", "workspaceId": "ws", "status": "running"}
            self.assertIs(check(local, parent), True)
            for invalid in [None, {"id": "other"}, {"workspaceId": "other"}, {"archivedAt": 1}, {"status": "closed"}]:
                self.assertIs(check(local, {**parent, **invalid} if invalid else None), False)
            for server in ["other", "", None]:
                self.assertIs(check({**local, "labels": {**local["labels"], "paseo.parent-server-id": server}}, parent), False)
            bad_cases = [
                ("missing-native-handle", {**base, "persistence": {**base["persistence"], "nativeHandle": None}}),
                ("empty-session-id", {**base, "persistence": {**base["persistence"], "sessionId": "   "}}),
                ("wrong-provider", {**base, "persistence": {**base["persistence"], "provider": "other"}}),
                ("archived", {**base, "archivedAt": 1}),
                ("not-closed", {**base, "status": "idle"}),
                ("active-turn", {**base, "activeTurn": "turn-1"}),
                ("waiting-on", {**base, "waitingOn": 1}),
                ("pending-permission", {**base, "pendingPermissions": [{}]}),
                ("attention-non-finished", {**base, "requiresAttention": True, "attentionReason": "permission"}),
                ("wrong-parent", {**base, "labels": {**base["labels"], "paseo.parent-agent-id": "other"}}),
                ("wrong-server", {**base, "labels": {**base["labels"], "paseo.parent-server-id": "other"}}),
                ("wrong-label", {**base, "labels": {**base["labels"], "x-scope": "other"}}),
            ]
            for label, obj in bad_cases:
                with self.subTest(case=label):
                    self.assertIs(check(obj), False)

    def test_resident_legacy_tier_doctor_closed_and_transport_config(self):
        # TransportConfig: bindings_path, missing_bindings_default=False, custom note_prefix and request_label.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_missing = paseo_transport.TransportConfig(
                bindings_path=lambda: root / "missing.json",
                missing_bindings_default=False,
                note_prefix="custom-flow:",
                request_label="custom-flow-request",
            )
            with self.assertRaises(FileNotFoundError):
                paseo_transport._profiles({"providers": [{"provider": "p", "available": True}]}, [], [], config=cfg_missing)
            bindings = root / "bindings.json"
            bindings.write_text('{"p/m":["src"]}', encoding="utf-8")
            cfg_ok = paseo_transport.TransportConfig(
                bindings_path=lambda: bindings,
                missing_bindings_default=False,
                note_prefix="custom-flow:",
                request_label="custom-flow-request",
            )
            prof = paseo_transport._profiles(
                {"providers": [{"provider": "p", "available": True}]},
                [{"provider": "p", "model": "m", "notes": "custom-flow: role=reader priority=1"}],
                [{"sourceId": "src", "id": "src-1", "report": {"status": "available", "fetchedAt": "2999-01-01T00:00:00Z", "stale": False}}],
                config=cfg_ok,
            )
            self.assertTrue(prof["profiles"][0]["available"])
            self.assertEqual(prof["profiles"][0]["usageReportIds"], ["src-1"])

        # ops.run doctor_extension handles closed_residents without marking them stale.
        caller = "00000000-0000-4000-8000-000000000001"
        closed_id = "00000000-0000-4000-8000-000000000002"

        class FakeRouter:
            state = {"tasks": {"t": {"pending": {"stage": "subscribe", "owner": caller, "workspace": "ws", "choice": {"agent": closed_id}}}}}

            def resolve_caller(self, args):
                return caller, [{"agentId": closed_id, "labels": {router.SCOPE: "s", router.PROFILE: "Singleton", "paseo.parent-agent-id": caller}}]

            def call(self, name, **kw):
                if name == "profile_settings":
                    return []
                if name == "subscriptions":
                    return [closed_id]
                return {"status": "closed", "snapshot": {"id": closed_id, "parentAgentId": caller, "model": "m"}}

        class ClosedExt:
            def prepare(self, args, c):
                return {"seen": []}

            def observe(self, st, aid, a, labels, info, snap, edges):
                if labels.get(router.PROFILE) == "Singleton":
                    st["seen"].append(aid)
                    return True
                return False

            def finalize(self, st):
                return {"residents": st["seen"]}

        args = cli.parser().parse_args(["doctor", "--session", caller, "--workspace", "ws"])
        doc = ops.run(FakeRouter(), args, doctor_extension=ClosedExt())
        self.assertEqual(doc["residents"], [closed_id])
        self.assertEqual(doc["staleSubscriptions"], [])
        self.assertEqual(doc["pending"][0]["action"], "resume-original")

        # Public Policy with legacy_tier_scope allows cancelling an unsent pre-upgrade subscribe checkpoint.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            prompt = root / "prompt.md"
            prompt.write_text("Legacy brief", encoding="utf-8")
            policy = router.Policy(
                routes=router.DEFAULT_ROUTES,
                reader_roles=frozenset(router.READER_ROLES),
                review_roles=frozenset(router.REVIEWS),
                reviewer_roles=router.REVIEWER_ROLES,
                delegating_implementers=router.DELEGATING_IMPLEMENTERS,
                subdelegation_roles=router.SUBDELEGATION_ROLES,
                legacy_tier_scope="implementer",
            )
            sess = router.digest(caller, caller)
            tk = router.digest("ws", "legacy-task")
            old_scope = router.digest(sess, tk, "implementer", None, None)
            old_req = router.digest(old_scope, None, "Legacy brief", None, None)
            state = {
                "tasks": {
                    tk: {
                        "pending": {
                            "stage": "subscribe",
                            "owner": caller,
                            "workspace": "ws",
                            "request": old_req,
                            "attempt": old_req,
                            "retired": [],
                            "choice": {"action": "create", "profile": "Implementer", "agent": "legacy-child"},
                        }
                    }
                }
            }

            def fake(tool, **kw):
                if tool == "list_agents":
                    return {"agents": [{"agentId": caller, "workspaceId": "ws", "status": "idle", "labels": {}}]}
                if tool == "get_agent_status":
                    return {"status": "idle", "snapshot": {"id": caller, "model": "m", "parentAgentId": None}}
                raise AssertionError(tool)

            cancel_args = cli.parser().parse_args(
                ["recover", "complex-implementer", "--session", caller, "--workspace", "ws", "--task", "legacy-task", "--prompt-file", str(prompt), "--cancel-subscription", "legacy-child"]
            )
            with patch.object(router, "CONFIG_DIR", root), patch.dict(os.environ, {}, clear=True):
                res = router.Router(fake, state, lambda: None, 1000, policy=policy).run(cancel_args)
            self.assertEqual(res, {"action": "cancelled", "agent": "legacy-child", "sent": False})
            self.assertNotIn("pending", state["tasks"][tk])
            self.assertEqual(state["tasks"][tk]["frames"][old_scope]["cancelled"], ["legacy-child"])


if __name__ == "__main__":
    unittest.main()
