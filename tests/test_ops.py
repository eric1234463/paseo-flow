"""Coordinator-only doctor, attach, recovery, and Pi reader sync tests."""

import json
import unittest
from unittest.mock import Mock

from paseo_flow import cli, ops, router
import test_router as fixtures


class Operations(unittest.TestCase):
    setUp = fixtures.RoutingTests.setUp
    route = fixtures.RoutingTests.route

    def recover(self, role="reader", *extra):
        args = cli.parser().parse_args(
            [
                "recover",
                role,
                "--session",
                self.caller,
                "--workspace",
                "ws",
                "--task",
                "task",
                "--prompt-file",
                str(self.prompt),
                *extra,
            ]
        )
        return router.Router(self.paseo, self.state, lambda: None, self.now).run(args)

    def test_recover_only_original_unsent(self):
        with self.assertRaises(router.Blocked):
            self.recover()
        child = self.route("reader", "--await-notify")["agent"]
        self.assertEqual(self.recover()["action"], "subscribe")
        self.prompt.write_text("other")
        with self.assertRaises(router.Blocked):
            self.recover()
        self.prompt.write_text("Original private brief")
        self.paseo.subscribed = True
        self.assertEqual(self.recover()["agent"], child)
        with self.assertRaises(router.Blocked):
            self.recover()
        self.assertEqual([s["activeTurnBehavior"] for s in self.paseo.steps("send_agent_prompt")], ["steer"])

    def test_recover_keeps_original_queue_behavior_and_rejects_mismatch(self):
        child = self.route("reader", "--await-notify", "--behavior", "queue")["agent"]
        self.paseo.subscribed = True
        with self.assertRaisesRegex(router.Blocked, "original --behavior"):
            self.recover("reader", "--behavior", "steer")
        self.assertFalse(self.paseo.steps("send_agent_prompt"))
        self.assertEqual(self.recover()["agent"], child)
        self.assertEqual([s["activeTurnBehavior"] for s in self.paseo.steps("send_agent_prompt")], ["queue"])

    def test_repeated_awaited_dispatch_keeps_original_queue_behavior(self):
        child = self.route("reader", "--await-notify", "--behavior", "queue")["agent"]
        self.paseo.subscribed = True
        self.assertEqual(self.route("reader", "--await-notify")["agent"], child)
        self.assertEqual([s["activeTurnBehavior"] for s in self.paseo.steps("send_agent_prompt")], ["queue"])
        self.assertEqual(self.paseo.steps("send_agent_prompt")[0]["prompt"].splitlines()[0],
                         "Original private brief")

    def test_confirmed_not_sent_keeps_original_queue_behavior(self):
        self.paseo.timeout = "send_agent_prompt"
        with self.assertRaisesRegex(router.Blocked, "outcome uncertain"):
            self.route("reader", "--behavior", "queue")
        self.paseo.timeout = None
        with self.assertRaisesRegex(router.Blocked, "original --behavior"):
            self.route("reader", "--confirmed-not-sent", "--behavior", "steer")
        self.route("reader", "--confirmed-not-sent")
        self.assertEqual([s["activeTurnBehavior"] for s in self.paseo.steps("send_agent_prompt")],
                         ["queue", "queue"])

    def test_legacy_subscription_checkpoint_keeps_queue_behavior(self):
        child = self.route("reader", "--await-notify")["agent"]
        pending = next(iter(self.state["tasks"].values()))["pending"]
        del pending["activeTurnBehavior"]  # Journals from before --behavior.
        self.paseo.subscribed = True
        self.assertEqual(self.recover()["agent"], child)
        self.assertEqual([s["activeTurnBehavior"] for s in self.paseo.steps("send_agent_prompt")], ["queue"])

    def test_recovered_implementation_uses_verified_launch_rules(self):
        child = self.route("implementer", "--await-notify", "--behavior", "queue")["agent"]
        self.assertFalse(self.paseo.steps("send_agent_prompt"))
        self.paseo.subscribed = True
        self.assertEqual(self.recover("implementer")["agent"], child)
        self.assertEqual(self.route("implementer")["action"], "already-sent")
        send, = self.paseo.steps("send_agent_prompt")
        self.assertEqual(send["activeTurnBehavior"], "queue")
        self.assertEqual(send["prompt"].splitlines()[0], "Original private brief")
        self.assertNotIn(router.IMPLEMENTER_REPORTING_POLICY, send["prompt"])
        self.assertIn("authorized for this turn only", send["prompt"])
        self.assertIn("launchRules", self.state["dispatchRecords"][child])

    def test_recover_without_launch_proof_keeps_full_implementation_guard(self):
        child = self.route("implementer", "--await-notify")["agent"]
        pending = next(iter(self.state["tasks"].values()))["pending"]
        del pending["launchRules"]
        self.paseo.subscribed = True
        self.assertEqual(self.recover("implementer")["agent"], child)
        send, = self.paseo.steps("send_agent_prompt")
        self.assertEqual(send["prompt"].splitlines()[0], "Original private brief")
        self.assertIn("authorized for this turn only", send["prompt"])
        self.assertIn("dispatch <role>", send["prompt"])
        self.assertTrue(send["prompt"].endswith(router.IMPLEMENTER_REPORTING_POLICY))
        self.assertNotIn("launchRules", self.state["dispatchRecords"][child])

    def test_uncertain_never_auto_send(self):
        self.paseo.timeout = "send_agent_prompt"
        with self.assertRaises(router.Blocked):
            self.route("reader")
        self.paseo.timeout = None
        with self.assertRaises(router.Blocked):
            self.recover()
        self.assertEqual(len(self.paseo.steps("send_agent_prompt")), 1)

    def test_diagnostic_redaction(self):
        raw = (
            b'{"type":"reasoning","text":"private"}\n'
            b'{"type":"tool_call","error":"private"}\n'
            b'bad\n'
            b'{"type":"private"}\n'
        )
        d = ops.count_events(raw)
        self.assertNotIn("private", json.dumps(d))
        self.assertEqual((d["errors"], d["invalid"]), (1, 1))

    def test_review_model_pinned_and_reader_syncable(self):
        self.assertFalse(ops.syncable("diff-review-agent", "Reader"))
        self.assertFalse(ops.syncable("reader", "Reviewer"))
        self.assertTrue(ops.syncable("reader", "Reader"))
        self.assertTrue(ops.syncable("Explore", "Fallback Reader"))

    def test_only_unique_empty_create_recovered(self):
        self.paseo.timeout = "create_agent"
        with self.assertRaises(router.Blocked):
            self.route("reader", "--behavior", "queue")
        self.paseo.timeout = None
        with self.assertRaises(router.Blocked):
            self.recover()
        labels = self.paseo.steps("create_agent")[0]["labels"]
        row = dict(
            agentId="child",
            parentAgentId=self.caller,
            workspaceId="ws",
            labels=labels,
            status="idle",
            waitingOn=0,
            lastUserMessageAt="previous",
        )
        self.paseo.agents["child"] = row
        with self.assertRaises(router.Blocked):
            self.recover()
        row["lastUserMessageAt"] = None
        self.paseo.agents["duplicate"] = {**row, "agentId": "duplicate"}
        with self.assertRaises(router.Blocked):
            self.recover()
        del self.paseo.agents["duplicate"]
        self.assertEqual(self.recover()["agent"], "child")
        self.assertEqual(len(self.paseo.steps("create_agent")), 1)
        self.assertFalse(self.paseo.steps("send_agent_prompt"))
        self.paseo.subscribed = True
        self.assertEqual(self.recover("reader", "--behavior", "queue")["agent"], "child")
        self.assertIn(router.READ_ONLY, self.paseo.steps("send_agent_prompt")[-1]["prompt"])
        self.assertNotIn("launchRules", self.state["dispatchRecords"]["child"])
        self.assertEqual([s["activeTurnBehavior"] for s in self.paseo.steps("send_agent_prompt")], ["queue"])

    def test_no_model_switch_when_busy_or_quota_blocked(self):
        r = Mock(now=self.now)
        target = self.paseo.profiles["Reader"]
        r.call.return_value = [target]
        snap = dict(provider="pi", model="old", status="running", permissions=[])
        args = Mock(role="reader")

        def sync():
            ops.sync(r, args, self.caller, "child", {router.PROFILE: "Reader"}, snap)

        with self.assertRaises(router.Blocked):
            sync()
        snap["status"] = "idle"
        r.refresh.return_value = {
            "snapshot": {"profiles": [{**target, "available": False}], "usage": {}}
        }
        with self.assertRaises(router.Blocked):
            sync()
        r.refresh.return_value["snapshot"]["profiles"] = [target]
        r.verify_child_parent.return_value = snap.copy()
        with self.assertRaises(router.Blocked):
            sync()
        r.verify_child_parent.return_value = target
        sync()
        self.assertEqual(r.call.call_args.args[0], "sync_model")

    def test_reviewer_recovery_rejects_other_frame_and_changed_parent(self):
        args = ["--frame", "A"]
        child = self.route("reviewer", "--await-notify", *args)["agent"]
        with self.assertRaises(router.Blocked):
            self.recover("reviewer", "--frame", "B")
        self.paseo.agents[child]["parentAgentId"] = "foreign"
        with self.assertRaises(router.Blocked):
            self.recover("reviewer", *args)
        self.assertFalse(self.paseo.steps("send_agent_prompt"))

    def test_doctor_is_scoped_and_read_only(self):
        r = Mock()
        labels = {
            router.PROFILE: "Reader",
            router.SCOPE: "scope",
            "paseo.parent-agent-id": self.caller,
        }
        r.resolve_caller.return_value = (
            self.caller,
            [dict(agentId=i, labels=labels) for i in ("child", "old", "foreign")],
        )
        r.state = {
            "tasks": {"x": {"pending": {"stage": "subscribe", "choice": {"agent": "child"}}}}
        }

        def call(name, **kw):
            if name == "subscriptions":
                return ["old"]
            if name == "profile_settings":
                return [self.paseo.profiles["Reader"]]
            self.assertEqual(name, "get_agent_status")
            aid = kw["agentId"]
            return dict(
                status="closed" if aid == "old" else "idle",
                snapshot={
                    "id": aid,
                    "parentAgentId": "other" if aid == "foreign" else self.caller,
                    "provider": "pi",
                    "model": "old",
                },
            )

        r.call.side_effect = call
        d = ops.run(r, Mock(command="doctor", workspace="ws"))
        self.assertEqual(
            set(d),
            {
                "children",
                "pending",
                "subscriptionCount",
                "staleSubscriptions",
                "parentMismatches",
                "unverifiedOutsideScope",
            },
        )
        self.assertEqual(d["staleSubscriptions"], ["old"])
        self.assertEqual(d["parentMismatches"], ["foreign"])
        self.assertEqual(d["pending"][0]["action"], "subscribe-then-resume")
        self.assertTrue(d["children"][0]["drift"])
        r.persist.assert_not_called()

    def test_attach_rejects_non_uuid_and_leaf(self):
        args = cli.parser().parse_args(
            ["attach", "not-a-uuid", "--session", self.caller, "--workspace", "ws"]
        )
        with self.assertRaisesRegex(router.Blocked, "full child UUID"):
            router.Router(self.paseo, self.state, lambda: None, self.now).run(args)
        self.state["workers"] = [self.caller]
        leaf_args = cli.parser().parse_args(
            [
                "attach",
                "00000000-0000-4000-8000-000000000099",
                "--session",
                self.caller,
                "--workspace",
                "ws",
            ]
        )
        with self.assertRaisesRegex(router.Blocked, "leaf cannot delegate"):
            router.Router(self.paseo, self.state, lambda: None, self.now).run(leaf_args)

    def test_same_awaited_dispatch_auto_recovers_empty_child(self):
        self.paseo.timeout = "create_agent"
        with self.assertRaises(router.Blocked):
            self.route("reader", "--await-notify")
        self.paseo.timeout = None
        self.paseo.agents["unique"] = dict(
            agentId="unique",
            parentAgentId=self.caller,
            workspaceId="ws",
            labels=self.paseo.steps("create_agent")[0]["labels"],
            status="idle",
            lastUserMessageAt=None,
            waitingOn=0,
        )
        self.assertEqual(self.route("reader", "--await-notify")["action"], "subscribe")
        self.assertFalse(self.paseo.steps("send_agent_prompt"))
        self.paseo.subscribed = True
        self.assertEqual(self.route("reader", "--await-notify")["agent"], "unique")
        self.assertEqual(len(self.paseo.steps("send_agent_prompt")), 1)
        self.assertEqual(len(self.paseo.steps("create_agent")), 1)


if __name__ == "__main__":
    unittest.main()
