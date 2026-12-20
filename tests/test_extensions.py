"""Extension-seam tests proving custom policies do not contaminate public defaults."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from paseo_flow import cli, discovery, ops, paseo_transport, router


class ExtensionSeamTests(unittest.TestCase):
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


if __name__ == "__main__":
    unittest.main()
