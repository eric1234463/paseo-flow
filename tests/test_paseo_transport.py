"""Local Paseo transport unit tests with synthetic fixtures."""

import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from paseo_flow import paseo_transport as t
from paseo_flow import router

CALLER_A = "00000000-0000-4000-8000-000000000011"
CALLER_B = "00000000-0000-4000-8000-000000000022"


class Transport(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.config_dir = self.root / "config"
        self.config_dir.mkdir()
        for swap in (
            patch.object(t, "HERE", self.root),
            patch.object(router, "CONFIG_DIR", self.config_dir),
        ):
            swap.start()
            self.addCleanup(swap.stop)

    def test_turn_verification_uses_owner_client_not_cli_user_message_logs(self):
        proof = dict(
            agentId=CALLER_A, workspace="ws", parentAgentId=CALLER_B, sourceAgentId=CALLER_B,
            messageId=CALLER_B, tokenHash="a" * 64, issuedAtMs=5000, requireActive=True,
        )
        marker = {"epoch": "e1", "seq": 1, "turnId": "turn-1"}
        with patch.object(t, "_cli", return_value={}) as cli, patch.object(t, "_client", return_value=marker) as client:
            self.assertEqual(t.call("verify_delivered_turn", **proof), marker)
            cli.assert_called_once_with("status")
            client.assert_called_once_with({}, {"verifyDeliveredTurn": proof}, client_id_prefix="paseo-flow-")

    def test_invocation_checks_worker_and_limits_mutations_to_launch_owner(self):
        invocation = {"workerPid": 20, "daemonPid": 10}
        with patch.object(t, "_cli", return_value={"workerPid": 99}) as cli, patch.object(t, "_client") as client:
            self.assertIsNone(t.call("verify_delivered_turn", invocation=invocation))
            client.assert_not_called()
            with t.scoped_environment({"PATH": "/usr/bin"}, origin=(20, 10)):
                with self.assertRaisesRegex(RuntimeError, "worker changed before mutation"):
                    t.call("sync_model")
                client.assert_not_called()
                cli.return_value = {"workerPid": 20}
                t.call("sync_model", agentId=CALLER_A)
                client.assert_called_once_with({"workerPid": 20}, {
                    "expectedDaemonPid": 10, "syncModel": {"agentId": CALLER_A},
                }, client_id_prefix="paseo-flow-")
            client.reset_mock()
            t.call("sync_model", agentId=CALLER_A)
            self.assertNotIn("expectedDaemonPid", client.call_args.args[1])

    def test_dispatch_options(self):
        with patch.dict(os.environ, {}, clear=True), \
             patch.object(t, "_cli", side_effect=[[dict(workspaceId="ws", cwd="/repo")], {}]), \
             patch.object(t, "_client") as create:
            t.call(
                "create_agent",
                workspaceId="ws",
                provider="pi/vendor/model",
                title="test",
                settings=dict(features={"fast_mode": True}, systemPrompt="role", modeId="test"),
                labels={router.REQUEST: "stable"},
                callerAgentId=CALLER_A,
            )
            req = create.call_args.args[1]
            self.assertNotIn("initialPrompt", req)
            self.assertEqual(req["idempotencyKey"], "stable")
            self.assertEqual(req["model"], "vendor/model")
            self.assertEqual(req["providerOptions"], {"fast_mode": True})
            self.assertEqual(req["systemPrompt"], "role")
            self.assertEqual(req["modeId"], "test")
            self.assertEqual(req["cwd"], "/repo")
            self.assertEqual(req["callerAgentId"], CALLER_A)

    def test_rejects_single_phase_creation_before_contacting_paseo(self):
        with patch.dict(os.environ, {}, clear=True), \
             patch.object(t, "_cli") as cli, \
             patch.object(t, "_client") as create:
            with self.assertRaises(RuntimeError):
                t.call(
                    "create_agent",
                    workspaceId="ws",
                    provider="p/m",
                    title="test",
                    initialPrompt="private",
                    labels={router.REQUEST: "req"},
                    callerAgentId=CALLER_A,
                )
            cli.assert_not_called()
            create.assert_not_called()

    def test_send_requires_matching_target_and_positive_acknowledgement(self):
        for status in ("sent", "queued"):
            for override in (None, "steer", "queue"):
                with self.subTest(status=status, override=override), patch.object(
                    t, "_cli", return_value=dict(agentId="id", status=status)
                ) as cli:
                    options = {"activeTurnBehavior": override} if override else {}
                    self.assertEqual(
                        t.call("send_agent_prompt", agentId="id", prompt="hello", **options),
                        {"success": True, "deliveryStatus": status},
                    )
                    args = cli.call_args.args
                    self.assertEqual(args[args.index("--behavior") + 1], override or "steer")
        for result in (
            dict(agentId="other", status="queued"),
            dict(status="sent"),
            dict(agentId="id", status="error"),
            dict(agentId="id"),
        ):
            with self.subTest(result=result), patch.object(t, "_cli", return_value=result) as cli:
                with self.assertRaises(RuntimeError):
                    t.call("send_agent_prompt", agentId="id", prompt="hello")
                cli.assert_called_once()

    def test_session_caller_reaches_send_subprocess_through_positional_cli_wrapper(self):
        def cli_wrapper(*args):
            self.assertNotIn("PASEO_AGENT_ID", os.environ)
            return t._cli(*args)

        config = t.TransportConfig(cli_fn=cli_wrapper)
        with patch.dict(os.environ, {"EXAMPLE_ENV": "preserve"}, clear=True), \
             patch.object(t.subprocess, "run") as run:
            run.return_value.stdout = '{"agentId":"id","status":"queued"}'
            result = t.call(
                "send_agent_prompt", config=config, agentId="id", prompt="hello",
                callerAgentId=CALLER_A, activeTurnBehavior="queue",
            )
            self.assertEqual(result["deliveryStatus"], "queued")
            argv = run.call_args.args[0]
            self.assertEqual(argv[argv.index("--behavior") + 1], "queue")
            self.assertEqual(run.call_args.kwargs["env"], {
                "EXAMPLE_ENV": "preserve", "PASEO_AGENT_ID": CALLER_A,
            })
            self.assertNotIn("PASEO_AGENT_ID", os.environ)
            t._cli("send", "id", "--no-wait")
            self.assertIsNone(run.call_args.kwargs.get("env"))

    def test_send_keeps_inherited_caller_identity(self):
        with patch.dict(os.environ, {"PASEO_AGENT_ID": CALLER_A}, clear=True), \
             patch.object(t.subprocess, "run") as run:
            run.return_value.stdout = '{"agentId":"id","status":"sent"}'
            t.call("send_agent_prompt", agentId="id", prompt="hello", callerAgentId=CALLER_A)
            self.assertEqual(run.call_args.kwargs["env"]["PASEO_AGENT_ID"], CALLER_A)
            self.assertEqual(os.environ["PASEO_AGENT_ID"], CALLER_A)

    def test_send_rejects_conflicting_or_invalid_caller_before_cli(self):
        for inherited, caller in ((CALLER_A, CALLER_B), ("not-an-id", CALLER_A), ("", "not-an-id")):
            with self.subTest(inherited=inherited, caller=caller), \
                 patch.dict(os.environ, {"PASEO_AGENT_ID": inherited}, clear=True), \
                 patch.object(t, "_cli") as cli:
                with self.assertRaises(RuntimeError):
                    t.call("send_agent_prompt", agentId="id", prompt="hello", callerAgentId=caller)
                cli.assert_not_called()
                self.assertEqual(os.environ["PASEO_AGENT_ID"], inherited)

    def test_failed_wrapped_send_does_not_leak_session_caller(self):
        def cli_wrapper(*args):
            raise RuntimeError("test send failure")

        config = t.TransportConfig(cli_fn=cli_wrapper)
        with patch.dict(os.environ, {}, clear=True), patch.object(t.subprocess, "run") as run:
            with self.assertRaisesRegex(RuntimeError, "test send failure"):
                t.call("send_agent_prompt", config=config, agentId="id", prompt="hello", callerAgentId=CALLER_A)
            self.assertNotIn("PASEO_AGENT_ID", os.environ)
            run.return_value.stdout = '{}'
            t._cli("send", "id", "--no-wait")
            self.assertIsNone(run.call_args.kwargs.get("env"))

    def test_missing_or_stale_usage_and_invalid_bindings(self):
        (self.config_dir / "usage-sources.json").write_text(
            '{"p/a":["source"],"p/b":"unmetered"}', encoding="utf-8"
        )
        result = t._profiles(
            dict(providers=[dict(provider="p", available=True)]),
            [dict(provider="p", model=m) for m in "abc"],
            [],
        )
        a, b, c = result["profiles"]
        self.assertEqual(result["usage"][a["usageReportIds"][0]]["status"], "unavailable")
        self.assertEqual(b["usageReportIds"], [])
        self.assertFalse(c["available"])
        self.assertTrue(t._stale({"fetchedAt": "2001-01-01T00:00:00Z"}))
        self.assertTrue(t._stale({}))

        (self.config_dir / "usage-sources.json").write_text("[]", encoding="utf-8")
        with self.assertRaisesRegex(RuntimeError, "Invalid usage-sources.json"):
            t._profiles(dict(providers=[dict(provider="p", available=True)]), [], [])

    def test_no_retry_or_prompt_in_arguments(self):
        with patch.object(t, "_cli", side_effect=RuntimeError("uncertain")) as send:
            with self.assertRaises(RuntimeError):
                t.call("send_agent_prompt", agentId="id", prompt="private")
            self.assertEqual(send.call_count, 1)
            self.assertNotIn("private", send.call_args.args)
            self.assertFalse(Path(send.call_args.args[3]).exists())

    def test_usage_refresh_failed(self):
        status = dict(providers=[dict(provider="p", available=True)])
        reports = [dict(sourceId="src", id="ref", report=dict(status="available"))]
        (self.config_dir / "usage-sources.json").write_text('{"p/m":["src"]}', encoding="utf-8")
        with patch.object(t, "_cli", side_effect=[status, RuntimeError(), reports]), \
             patch.object(t, "_client", return_value=dict(profiles=[dict(provider="p", model="m")])):
            self.assertTrue(t.call("list_profiles")["usage"]["ref"]["stale"])

    def test_timeout_create_keeps_idempotency_key(self):
        args = dict(
            workspaceId="ws",
            provider="p/m",
            title="test",
            labels={router.REQUEST: "retry"},
            callerAgentId=CALLER_A,
        )
        with patch.dict(os.environ, {}, clear=True), \
             patch.object(t, "_cli", return_value=[dict(workspaceId="ws", cwd="/repo")]), \
             patch.object(t, "_client", side_effect=RuntimeError("timeout")) as create:
            for _ in range(2):
                with self.assertRaises(RuntimeError):
                    t.call("create_agent", **args)
            self.assertEqual(
                [c.args[1]["idempotencyKey"] for c in create.call_args_list],
                ["retry", "retry"],
            )

    def test_create_agent_caller_payload_without_env_mutation(self):
        args = dict(
            workspaceId="ws",
            provider="p/m",
            title="test",
            labels={router.REQUEST: "req-1"},
        )
        with patch.dict(os.environ, {}, clear=True), \
             patch.object(t, "_cli", side_effect=[[dict(workspaceId="ws", cwd="/repo")], {}]), \
             patch.object(t, "_client") as create:
            t.call("create_agent", callerAgentId=CALLER_A, **args)
            req = create.call_args.args[1]
            self.assertEqual(req["callerAgentId"], CALLER_A)
            self.assertNotIn("PASEO_AGENT_ID", os.environ)

        with patch.dict(os.environ, {"PASEO_AGENT_ID": CALLER_B}, clear=True), \
             patch.object(t, "_cli", side_effect=[[dict(workspaceId="ws", cwd="/repo")], {}]), \
             patch.object(t, "_client") as create:
            t.call("create_agent", **args)
            self.assertEqual(create.call_args.args[1]["callerAgentId"], CALLER_B)

        with patch.dict(os.environ, {}, clear=True), \
             patch.object(t, "_cli", return_value=[dict(workspaceId="ws", cwd="/repo")]), \
             patch.object(t, "_client") as create:
            with self.assertRaises(RuntimeError):
                t.call("create_agent", **args)
            create.assert_not_called()

        with patch.dict(os.environ, {}, clear=True), \
             patch.object(t, "_cli", return_value=[dict(workspaceId="ws", cwd="/repo")]):
            with self.assertRaises(RuntimeError):
                t.call("create_agent", callerAgentId="   ", **args)

    def test_create_agent_requires_valid_uuid_caller(self):
        args = dict(
            workspaceId="ws",
            provider="p/m",
            title="test",
            labels={router.REQUEST: "req-1"},
        )
        with patch.dict(os.environ, {}, clear=True), \
             patch.object(t, "_cli", return_value=[dict(workspaceId="ws", cwd="/repo")]), \
             patch.object(t, "_client") as create:
            with self.assertRaises(RuntimeError):
                t.call("create_agent", **args)
            for bad in ("env-caller", "00000000", "   ", ""):
                with self.assertRaises(RuntimeError):
                    t.call("create_agent", callerAgentId=bad, **args)
            create.assert_not_called()

        for bad_env in ("env-caller", "   "):
            with patch.dict(os.environ, {"PASEO_AGENT_ID": bad_env}, clear=True), \
                 patch.object(t, "_cli", return_value=[dict(workspaceId="ws", cwd="/repo")]), \
                 patch.object(t, "_client") as create:
                with self.assertRaises(RuntimeError):
                    t.call("create_agent", callerAgentId=CALLER_A, **args)
                create.assert_not_called()

        with patch.dict(os.environ, {"PASEO_AGENT_ID": CALLER_A}, clear=True), \
             patch.object(t, "_cli", return_value=[dict(workspaceId="ws", cwd="/repo")]), \
             patch.object(t, "_client") as create:
            with self.assertRaises(RuntimeError):
                t.call("create_agent", callerAgentId=CALLER_B, **args)
            create.assert_not_called()

    def test_get_agent_status_allows_missing_parent(self):
        row = {"Id": "a1", "Status": "idle", "Model": "m", "Provider": "p", "Cwd": "/repo"}
        with patch.object(t, "_cli", return_value=row):
            status = t.call("get_agent_status", agentId="a1")
        self.assertIsNone(status["snapshot"]["parentAgentId"])
        self.assertIsNone(status["snapshot"]["workspaceId"])
        self.assertFalse(status["snapshot"]["archived"])

        row["WorkspaceId"] = "ws-a"
        with patch.object(t, "_cli", return_value=row):
            status = t.call("get_agent_status", agentId="a1")
        self.assertEqual(status["snapshot"]["workspaceId"], "ws-a")

    def test_list_workspaces_and_create_agent_workspace_guards(self):
        rows = [
            {"workspaceId": "ws-a", "cwd": "/a", "background": False, "name": "private-name"},
            {"workspaceId": "ws-b", "cwd": "/b", "archivedAt": 1},
        ]
        with patch.object(t, "_cli", return_value=rows) as cli:
            result = t.call("list_workspaces")
            bg_result = t.call("list_workspaces", includeBackground=True)
        self.assertEqual(cli.call_args_list[0].args, ("workspace", "ls"))
        self.assertEqual(cli.call_args_list[1].args, ("workspace", "ls", "--background"))
        self.assertEqual(result, bg_result)
        self.assertEqual(
            result,
            {
                "workspaces": [
                    {"workspaceId": "ws-a", "cwd": "/a", "background": False},
                    {"workspaceId": "ws-b", "cwd": "/b", "archivedAt": 1},
                ]
            },
        )
        for bad in ({}, ["not-a-dict"]):
            with patch.object(t, "_cli", return_value=bad), self.assertRaises(RuntimeError):
                t.call("list_workspaces")

        args = dict(
            workspaceId="ws-a",
            provider="p/m",
            title="test",
            labels={router.REQUEST: "req-1"},
            callerAgentId=CALLER_A,
        )
        for bad_rows in (
            [{"workspaceId": "ws-a", "cwd": "/a1"}, {"workspaceId": "ws-a", "cwd": "/a2"}],
            [{"workspaceId": "ws-a", "cwd": "/a", "archivedAt": 1}],
            [{"workspaceId": "ws-a", "cwd": "/a", "archived": True}],
            [{"workspaceId": "ws-a", "cwd": "/a", "background": True}],
            [{"workspaceId": "ws-a", "cwd": "   "}],
            [],
        ):
            with self.subTest(rows=bad_rows), \
                 patch.dict(os.environ, {}, clear=True), \
                 patch.object(t, "_cli", return_value=bad_rows), \
                 patch.object(t, "_client") as create:
                with self.assertRaises(RuntimeError):
                    t.call("create_agent", **args)
                create.assert_not_called()

    def test_list_agents_global_preserves_workspace_ids(self):
        raw = [
            dict(id="a1", name="one", status="idle", workspaceId="parent-ws", provider="p", cwd="/p"),
            dict(id="a2", name="two", status="idle", workspaceId="target-ws", provider="p", cwd="/t"),
        ]
        with patch.object(t, "_cli", return_value=raw) as cli:
            all_rows = t.call("list_agents", workspaceId=None)["agents"]
            target_rows = t.call("list_agents", workspaceId="target-ws")["agents"]
        self.assertEqual(
            [(r["agentId"], r["workspaceId"]) for r in all_rows],
            [("a1", "parent-ws"), ("a2", "target-ws")],
        )
        self.assertEqual([(r["agentId"], r["workspaceId"]) for r in target_rows], [("a2", "target-ws")])
        self.assertEqual(cli.call_args.args, ("ls", "--global", "--background"))

    def test_subscription_matches_local_parent_and_child_only(self):
        db = self.root / "paseo.db"
        status = dict(localDaemon=True, home=str(self.root), serverId="local")
        with patch.object(t, "_cli", return_value=status):
            def check():
                return t.call("is_subscribed", caller="parent", agent="child")

            with self.assertRaises(RuntimeError):
                check()
            self.assertFalse(db.exists())
            con = sqlite3.connect(db)
            try:
                con.execute(
                    "CREATE TABLE agent_subscriptions(subscriber_agent_id,target_agent_id,target_server_id)"
                )
                con.executemany(
                    "INSERT INTO agent_subscriptions VALUES(?,?,?)",
                    [
                        ("parent", "child", "remote"),
                        ("other", "child", None),
                        ("parent", "other", None),
                    ],
                )
                con.commit()
                self.assertFalse(check())
                self.assertEqual(t.call("subscriptions", caller="parent"), ["other"])
                con.execute("INSERT INTO agent_subscriptions VALUES('parent','child',NULL)")
                con.commit()
                self.assertTrue(check())
                self.assertEqual(sorted(t.call("subscriptions", caller="parent")), ["child", "other"])
            finally:
                con.close()


if __name__ == "__main__":
    unittest.main()
