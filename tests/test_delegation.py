"""Bounded two-level delegation tests. All Paseo outcomes are in-memory fakes."""

import copy
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from paseo_flow import cli, paseo_transport, router


class DelegationPaseo:
    def __init__(self):
        self.calls = []
        self.profiles = {}
        self.usage = {}
        self.agents = {}
        self.extra_agents = []
        self.workspaces = []
        self.timeout = None
        self.subscribed = set()
        self.create_override = None
        self.status_overrides = {}
        self.omit_inspect_workspace = False
        self.hook = None

    def add(self, name, provider, model, **fields):
        self.profiles[name] = dict(
            name=name,
            provider=provider,
            model=model,
            available=True,
            usageReportIds=[],
            **fields,
        )
        return self.profiles[name]

    def __call__(self, tool, **args):
        self.calls.append((tool, args))
        if self.timeout == tool:
            raise RuntimeError("private upstream output")
        if tool == "list_profiles":
            return dict(profiles=list(self.profiles.values()), usage=self.usage)
        if tool == "list_workspaces":
            return {"workspaces": list(self.workspaces)}
        if tool == "list_agents":
            rows = [*self.agents.values(), *self.extra_agents]
            ws = args.get("workspaceId")
            if ws is not None:
                rows = [r for r in rows if r.get("workspaceId") == ws]
            return {"agents": copy.deepcopy(rows)}
        if tool == "get_agent_status":
            aid = args["agentId"]
            if aid in self.status_overrides:
                res = copy.deepcopy(self.status_overrides[aid])
            else:
                agent = self.agents[aid]
                snap = dict(
                    id=agent["agentId"],
                    provider=agent.get("provider"),
                    model=agent.get("model"),
                    parentAgentId=agent.get("parentAgentId"),
                    archived=bool(agent.get("archivedAt") or agent.get("archived")),
                )
                if not self.omit_inspect_workspace:
                    snap["workspaceId"] = agent.get("workspaceId")
                res = dict(status=agent["status"], snapshot=snap)
            if self.hook is not None:
                self.hook(tool, args, res)
            return res
        if tool == "is_subscribed":
            return (args["caller"], args["agent"]) in self.subscribed
        if tool == "create_agent":
            aid = str(uuid4())
            provider, model = args["provider"].split("/", 1)
            self.agents[aid] = dict(
                agentId=aid,
                workspaceId=args["workspaceId"],
                status="idle",
                labels=copy.deepcopy(args["labels"]),
                provider=provider,
                model=model,
                parentAgentId=args.get("callerAgentId"),
                waitingOn=0,
                lastUserMessageAt=None,
            )
            if self.create_override is not None:
                return self.create_override(aid, args)
            return {
                "agentId": aid,
                "workspaceId": args["workspaceId"],
                "parentAgentId": args.get("callerAgentId"),
            }
        if tool == "send_agent_prompt":
            if self.hook is not None:
                self.hook(tool, args, None)
            return {"success": True, "deliveryStatus": "queued"}
        if tool == "profile_settings":
            return list(self.profiles.values())
        if tool == "sync_model":
            agent = self.agents[args["agentId"]]
            agent["model"] = args["model"]
            if args.get("thinking"):
                agent["thinkingOptionId"] = args["thinking"]
            if self.hook is not None:
                self.hook(tool, args, agent)
            return True
        raise AssertionError(tool)

    def steps(self, name):
        return [args for tool, args in self.calls if tool == name]


class TwoLevelDelegationTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root_dir = Path(folder.name)
        self.prompt = self.root_dir / "prompt.md"
        self.prompt.write_text("Parent secret brief", encoding="utf-8")
        self.sub_prompt = self.root_dir / "sub.md"
        self.sub_prompt.write_text("Child secret brief", encoding="utf-8")
        self.config = self.root_dir / "config.json"
        for role in (
            "Explore",
            "advisor",
            "plan-check-agent",
            "diff-review-agent",
            "implementation-agent",
        ):
            (self.root_dir / f"{role}.md").write_text(
                f"---\nmodel: ignored\n---\nRole body {role}\n", encoding="utf-8"
            )
        self.paseo = DelegationPaseo()
        self.state = {}
        self.now = 5000
        self.paseo.add("Reader", "pi", "vendor/reader-a")
        self.paseo.add("Fallback Reader", "pi", "vendor/reader-b")
        self.paseo.add("Implementer", "antigravity", "gemini-example-impl", modeId="full-access")
        self.paseo.add("Fallback Implementer", "pi", "vendor/impl-b", modeId="full-access")
        self.paseo.add("Fast Implementer", "antigravity", "gemini-example-fast", modeId="full-access")
        self.paseo.add(
            "Complex Implementer", "antigravity", "gemini-example-complex", modeId="full-access"
        )
        self.paseo.add("Small Implementer", "pi", "vendor/small-1", modeId="full-access")
        self.paseo.add("Reviewer", "codex", "model-review-a", modeId="auto-review")
        self.paseo.add("Advisor", "codex", "model-review-a")
        self.root = "00000000-0000-4000-8000-000000000001"
        self.other_ws_root = "00000000-0000-4000-8000-000000000002"
        self.paseo.agents[self.root] = dict(
            agentId=self.root,
            workspaceId="ws",
            status="idle",
            labels={},
            provider="antigravity",
            model="gemini-example-impl",
        )
        self.paseo.workspaces = [
            dict(workspaceId="ws", cwd="/ws", background=False),
            dict(workspaceId="other-ws", cwd="/other", background=False),
        ]
        for swap in (
            patch.object(router, "CONFIG_DIR", self.root_dir),
            patch.object(router, "ROLE_DIR", self.root_dir),
            patch.object(router, "PASEO_CONFIG", self.config),
            patch.dict(os.environ, {}, clear=True),
        ):
            swap.start()
            self.addCleanup(swap.stop)

    def run_cmd(
        self,
        role,
        *extra,
        command="dispatch",
        session=None,
        workspace="ws",
        task="TASK-1",
        prompt_file=None,
        env=None,
    ):
        argv = [command, role, "--workspace", workspace, "--task", task]
        if session is not None:
            argv += ["--session", session]
        if command in ("dispatch", "recover"):
            argv += ["--prompt-file", str(prompt_file or self.prompt)]
        args = cli.parser().parse_args([*argv, *extra])
        ctx = (
            patch.dict(os.environ, env, clear=True)
            if env is not None
            else patch.dict(os.environ, {}, clear=True)
        )
        with ctx:
            return router.Router(self.paseo, self.state, lambda: None, self.now).run(args)

    def make_impl(self, role="implementer", task="TASK-1", extra=()):
        res = self.run_cmd(role, *extra, session=self.root, task=task)
        impl = res["agent"]
        prefix = router.subtask_prefix("ws", task, impl)
        return impl, prefix, res

    def test_brief_content_for_capable_implementers_and_leaf_roles(self):
        for role in sorted(router.DELEGATING_IMPLEMENTERS):
            with self.subTest(role=role):
                task = f"TASK-{role}"
                preview = self.run_cmd(role, "--dry-run", session=self.root, task=task)
                guard = preview["turnGuard"]
                self.assertNotIn(router.LEAF, guard)
                self.assertIn(f"{task}/sub/<assigned-tag>/", guard)
                self.assertIn("ws", guard)
                self.assertIn("reader, Explore, small-implementer", guard)
                self.assertIn("paseo-flow dispatch", guard)
                self.assertIn("paseo-flow recover", guard)
                self.assertIn("subscribe_agent", guard)
                self.assertIn("root coordinator", guard)

                impl, prefix, _ = self.make_impl(role, task=task)
                sent = self.paseo.steps("send_agent_prompt")[-1]["prompt"]
                self.assertNotIn(router.LEAF, sent)
                self.assertIn(prefix, sent)
                self.assertIn(impl, sent)
                self.assertIn("Parent secret brief", sent)

                self.prompt.write_text("Follow-up brief", encoding="utf-8")
                reuse_preview = self.run_cmd(role, "--dry-run", session=self.root, task=task)
                self.assertEqual(reuse_preview["action"], "reuse")
                self.assertIn(prefix, reuse_preview["turnGuard"])
                self.prompt.write_text("Parent secret brief", encoding="utf-8")

        for leaf_role, task, extra in (
            ("small-implementer", "TASK-S", ()),
            ("reader", "TASK-R", ()),
            ("Explore", "TASK-E", ()),
            ("diff-review-agent", "TASK-REV", ("--frame", "f1")),
        ):
            with self.subTest(leaf_role=leaf_role):
                preview = self.run_cmd(leaf_role, "--dry-run", *extra, session=self.root, task=task)
                self.assertTrue(preview["turnGuard"].startswith(router.LEAF))

    def test_all_capable_implementers_delegate_and_reuse_allowed_subroles(self):
        for impl_role in sorted(router.DELEGATING_IMPLEMENTERS):
            with self.subTest(impl_role=impl_role):
                impl, prefix, _ = self.make_impl(impl_role, task=f"T-{impl_role}")
                self.paseo.agents[impl]["status"] = "running"
                self.paseo.agents[impl]["labels"]["paseo.parent-agent-id"] = self.root
                for sub_role in sorted(router.SUBDELEGATION_ROLES):
                    sub_task = f"{prefix}{sub_role.lower()}-1"
                    env = {"PASEO_AGENT_ID": impl} if sub_role == "Explore" else {}
                    sess = "alias" if sub_role == "Explore" else impl
                    self.sub_prompt.write_text(f"First {sub_role}", encoding="utf-8")
                    created = self.run_cmd(
                        sub_role, session=sess, task=sub_task, prompt_file=self.sub_prompt, env=env
                    )
                    sub_id = created["agent"]
                    self.assertEqual(created["action"], "create")
                    self.assertEqual(self.paseo.agents[sub_id]["parentAgentId"], impl)
                    self.assertEqual(self.paseo.steps("send_agent_prompt")[-1]["prompt"], f"First {sub_role}")
                    self.assertIn(router.LEAF, self.paseo.steps("create_agent")[-1]["settings"]["systemPrompt"])
                    rec = self.state["dispatchRecords"][sub_id]
                    self.assertEqual(
                        (rec["depth"], rec["root"], rec["role"], rec["task"]),
                        (2, impl, sub_role, sub_task),
                    )

                    self.sub_prompt.write_text(f"Follow-up {sub_role}", encoding="utf-8")
                    reused = self.run_cmd(
                        sub_role, session=sess, task=sub_task, prompt_file=self.sub_prompt, env=env
                    )
                    self.assertEqual((reused["action"], reused["agent"]), ("reuse", sub_id))

                    other_task = f"{prefix}{sub_role.lower()}-2"
                    self.sub_prompt.write_text(f"Other task {sub_role}", encoding="utf-8")
                    other = self.run_cmd(
                        sub_role, session=sess, task=other_task, prompt_file=self.sub_prompt, env=env
                    )
                    self.assertEqual(other["action"], "create")
                    self.assertNotEqual(other["agent"], sub_id)

        serialized = json.dumps(self.state)
        self.assertNotIn("Parent secret brief", serialized)
        self.assertNotIn("First reader", serialized)

    def test_root_alias_session_and_follow_up_reuse_preserve_delegation(self):
        created = self.run_cmd(
            "implementer", session="root-alias", task="TASK-A", env={"PASEO_AGENT_ID": self.root}
        )
        impl = created["agent"]
        orig_req = self.state["dispatchRecords"][impl]["labels"][router.REQUEST]
        prefix = router.subtask_prefix("ws", "TASK-A", impl)
        sub = self.run_cmd("reader", session=impl, task=f"{prefix}r1", prompt_file=self.sub_prompt)
        self.assertEqual(sub["action"], "create")

        self.prompt.write_text("Parent follow-up", encoding="utf-8")
        reused_impl = self.run_cmd(
            "implementer", session="root-alias", task="TASK-A", env={"PASEO_AGENT_ID": self.root}
        )
        self.assertEqual((reused_impl["action"], reused_impl["agent"]), ("reuse", impl))
        self.assertEqual(self.state["dispatchRecords"][impl]["labels"][router.REQUEST], orig_req)
        self.assertIn(prefix, self.paseo.steps("send_agent_prompt")[-1]["prompt"])

        self.sub_prompt.write_text("Reader follow-up", encoding="utf-8")
        reused_sub = self.run_cmd(
            "reader", session=impl, task=f"{prefix}r1", prompt_file=self.sub_prompt
        )
        self.assertEqual((reused_sub["action"], reused_sub["agent"]), ("reuse", sub["agent"]))

    def test_fallback_profile_authority_follows_role_not_profile_name(self):
        impl, prefix, res = self.make_impl(
            "implementer", task="TASK-FB", extra=("--quota-failed", "Implementer")
        )
        self.assertEqual(res["profile"], "Fallback Implementer")
        sub = self.run_cmd("Explore", session=impl, task=f"{prefix}e1", prompt_file=self.sub_prompt)
        self.assertEqual(sub["action"], "create")

        small, small_prefix, small_res = self.make_impl(
            "small-implementer", task="TASK-SM-FB", extra=("--quota-failed", "Small Implementer")
        )
        self.assertEqual(small_res["profile"], "Implementer")
        with self.assertRaisesRegex(router.Blocked, "leaf cannot delegate"):
            self.run_cmd("reader", session=small, task=f"{small_prefix}r1", prompt_file=self.sub_prompt)

    def test_separate_implementers_and_small_do_not_share_scope_or_prefix(self):
        impl, impl_prefix, _ = self.make_impl("implementer", task="TASK-SAME")
        cimpl, cimpl_prefix, _ = self.make_impl("complex-implementer", task="TASK-SAME")
        small, small_prefix, _ = self.make_impl("small-implementer", task="TASK-SAME")
        self.assertEqual(len({impl, cimpl, small}), 3)
        self.assertNotEqual(impl_prefix, cimpl_prefix)

        with self.assertRaisesRegex(router.Blocked, "delegated task must use prefix"):
            self.run_cmd("reader", session=impl, task=f"{cimpl_prefix}r1", prompt_file=self.sub_prompt)
        with self.assertRaisesRegex(router.Blocked, "delegated task must use prefix"):
            self.run_cmd("reader", session=cimpl, task=f"{impl_prefix}r1", prompt_file=self.sub_prompt)
        with self.assertRaisesRegex(router.Blocked, "leaf cannot delegate"):
            self.run_cmd("reader", session=small, task=f"{small_prefix}r1", prompt_file=self.sub_prompt)

        self.paseo.timeout = "create_agent"
        with self.assertRaisesRegex(router.Blocked, "outcome uncertain"):
            self.run_cmd("reader", session=impl, task=f"{impl_prefix}shared", prompt_file=self.sub_prompt)
        self.paseo.timeout = None
        csub = self.run_cmd(
            "reader", session=cimpl, task=f"{cimpl_prefix}shared", prompt_file=self.sub_prompt
        )
        self.assertEqual(csub["action"], "create")

    def test_level2_quota_fallback_and_retirement(self):
        impl, prefix, _ = self.make_impl("implementer", task="TASK-Q")
        self.paseo.profiles["Reader"]["usageReportIds"] = ["r-quota"]
        self.paseo.usage["r-quota"] = dict(
            status="available",
            stale=False,
            fetchedAt="1970-01-01T01:23:20Z",
            windows=[dict(id="w", usedPct=100, remainingPct=0)],
        )
        r1 = self.run_cmd("reader", session=impl, task=f"{prefix}r1", prompt_file=self.sub_prompt)
        self.assertEqual(r1["profile"], "Fallback Reader")
        self.sub_prompt.write_text("Follow-up on fallback reader", encoding="utf-8")
        r2 = self.run_cmd("reader", session=impl, task=f"{prefix}r1", prompt_file=self.sub_prompt)
        self.assertEqual((r2["action"], r2["agent"], r2["profile"]), ("reuse", r1["agent"], "Fallback Reader"))

        s1 = self.run_cmd(
            "small-implementer",
            "--quota-failed",
            "Small Implementer",
            session=impl,
            task=f"{prefix}s1",
            prompt_file=self.sub_prompt,
        )
        self.assertEqual(s1["profile"], "Implementer")
        self.assertEqual(self.state["dispatchRecords"][s1["agent"]]["depth"], 2)
        self.assertEqual(self.state["dispatchRecords"][s1["agent"]]["role"], "small-implementer")
        with self.assertRaisesRegex(router.Blocked, "leaf cannot delegate"):
            self.run_cmd(
                "reader",
                session=s1["agent"],
                task=f"{router.subtask_prefix('ws', f'{prefix}s1', s1['agent'])}r",
                prompt_file=self.sub_prompt,
            )

        self.paseo.profiles["Fallback Reader"]["usageReportIds"] = ["r-quota"]
        with self.assertRaisesRegex(router.Blocked, "no eligible configured profile"):
            self.run_cmd("reader", session=impl, task=f"{prefix}r2", prompt_file=self.sub_prompt)

    def test_level2_subscription_recovery_and_confirmed_not_sent(self):
        impl, prefix, _ = self.make_impl("fast-implementer", task="TASK-REC")
        prep = self.run_cmd(
            "Explore", "--prepare-notify", session=impl, task=f"{prefix}e1", prompt_file=self.sub_prompt
        )
        self.assertEqual(prep["handoff"], {"next": "--await-notify"})
        self.assertTrue(prep["dry_run"])

        sub_wait = self.run_cmd(
            "Explore", "--await-notify", session=impl, task=f"{prefix}e1", prompt_file=self.sub_prompt
        )
        sub_id = sub_wait["agent"]
        self.assertEqual(sub_wait["action"], "subscribe")
        self.assertNotIn(sub_id, self.state["dispatchRecords"])
        self.paseo.subscribed.add((impl, sub_id))

        sends_before = len(self.paseo.steps("send_agent_prompt"))
        self.paseo.agents[self.root]["status"] = "closed"
        with self.assertRaisesRegex(router.Blocked, "root coordinator is not live"):
            self.run_cmd(
                "Explore", command="recover", session=impl, task=f"{prefix}e1", prompt_file=self.sub_prompt
            )
        self.paseo.agents[self.root]["status"] = "idle"

        self.paseo.agents[self.root]["workspaceId"] = "other-ws"
        with self.assertRaisesRegex(router.Blocked, "root coordinator unavailable in requested workspace"):
            self.run_cmd(
                "Explore", command="recover", session=impl, task=f"{prefix}e1", prompt_file=self.sub_prompt
            )
        self.paseo.agents[self.root]["workspaceId"] = "ws"

        self.paseo.agents[impl]["labels"]["paseo-flow-extra"] = "tampered"
        with self.assertRaisesRegex(router.Blocked, "labels mismatch"):
            self.run_cmd(
                "Explore", command="recover", session=impl, task=f"{prefix}e1", prompt_file=self.sub_prompt
            )
        del self.paseo.agents[impl]["labels"]["paseo-flow-extra"]

        self.paseo.agents[sub_id]["parentAgentId"] = self.root
        with self.assertRaisesRegex(router.Blocked, "parent mismatch"):
            self.run_cmd(
                "Explore", command="recover", session=impl, task=f"{prefix}e1", prompt_file=self.sub_prompt
            )
        self.paseo.agents[sub_id]["parentAgentId"] = impl

        self.assertEqual(len(self.paseo.steps("send_agent_prompt")), sends_before)
        recovered = self.run_cmd(
            "Explore", command="recover", session=impl, task=f"{prefix}e1", prompt_file=self.sub_prompt
        )
        self.assertEqual((recovered["action"], recovered["agent"]), ("create", sub_id))
        self.assertEqual(self.state["dispatchRecords"][sub_id]["depth"], 2)

        self.paseo.timeout = "create_agent"
        with self.assertRaisesRegex(router.Blocked, "outcome uncertain"):
            self.run_cmd(
                "reader", "--await-notify", session=impl, task=f"{prefix}r-empty", prompt_file=self.sub_prompt
            )
        self.paseo.timeout = None
        empty_labels = self.paseo.steps("create_agent")[-1]["labels"]
        created_empty = str(uuid4())
        self.paseo.agents[created_empty] = dict(
            agentId=created_empty,
            workspaceId="ws",
            status="idle",
            labels=dict(empty_labels),
            provider="pi",
            model="vendor/reader-a",
            parentAgentId=impl,
            waitingOn=0,
            lastUserMessageAt=None,
        )
        self.paseo.subscribed.add((impl, created_empty))
        self.paseo.agents[self.root]["parentAgentId"] = self.other_ws_root
        with self.assertRaisesRegex(router.Blocked, "must not have a parent"):
            self.run_cmd(
                "reader", command="recover", session=impl, task=f"{prefix}r-empty", prompt_file=self.sub_prompt
            )
        self.paseo.agents[self.root]["parentAgentId"] = None
        rec_empty = self.run_cmd(
            "reader", command="recover", session=impl, task=f"{prefix}r-empty", prompt_file=self.sub_prompt
        )
        self.assertEqual((rec_empty["action"], rec_empty["agent"]), ("create", created_empty))

        self.paseo.timeout = "send_agent_prompt"
        with self.assertRaisesRegex(router.Blocked, "outcome uncertain"):
            self.run_cmd(
                "small-implementer", session=impl, task=f"{prefix}s-send", prompt_file=self.sub_prompt
            )
        self.paseo.timeout = None
        self.paseo.agents[self.root]["status"] = "closed"
        sends_before = len(self.paseo.steps("send_agent_prompt"))
        with self.assertRaisesRegex(router.Blocked, "root coordinator is not live"):
            self.run_cmd(
                "small-implementer",
                "--confirmed-not-sent",
                session=impl,
                task=f"{prefix}s-send",
                prompt_file=self.sub_prompt,
            )
        self.assertEqual(len(self.paseo.steps("send_agent_prompt")), sends_before)
        self.paseo.agents[self.root]["status"] = "idle"
        retried = self.run_cmd(
            "small-implementer",
            "--confirmed-not-sent",
            session=impl,
            task=f"{prefix}s-send",
            prompt_file=self.sub_prompt,
        )
        self.assertEqual(retried["action"], "create")
        self.assertEqual(self.state["dispatchRecords"][retried["agent"]]["depth"], 2)

    def test_real_transport_inspect_missing_workspace_id(self):
        def call_with_real_inspect(tool, **args):
            if tool == "list_agents":
                res = self.paseo(tool, **args)
                for row in res["agents"]:
                    row.pop("parentAgentId", None)
                return res
            if tool == "get_agent_status":
                agent = self.paseo.agents[args["agentId"]]
                inspect_row = {
                    "Id": agent["agentId"],
                    "Status": agent["status"],
                    "Provider": agent.get("provider", "antigravity"),
                    "Model": agent.get("model", "gemini-example-impl"),
                    "Cwd": "/ws",
                    "ParentAgentId": agent.get("parentAgentId"),
                    "Archived": bool(agent.get("archivedAt")),
                }
                with patch.object(paseo_transport, "_cli", return_value=inspect_row):
                    return paseo_transport.call("get_agent_status", agentId=args["agentId"])
            return self.paseo(tool, **args)

        def run(role, session, task, prompt_file):
            args = cli.parser().parse_args(
                [
                    "dispatch",
                    role,
                    "--session",
                    session,
                    "--workspace",
                    "ws",
                    "--task",
                    task,
                    "--prompt-file",
                    str(prompt_file),
                ]
            )
            return router.Router(call_with_real_inspect, self.state, lambda: None, self.now).run(args)

        impl = run("implementer", self.root, "TASK-INSPECT", self.prompt)["agent"]
        prefix = router.subtask_prefix("ws", "TASK-INSPECT", impl)
        sub = run("reader", impl, f"{prefix}r1", self.sub_prompt)
        self.assertEqual(sub["action"], "create")

        saved_ws = self.paseo.agents[self.root]["workspaceId"]
        for bad_ws in ("other-ws", None, ""):
            self.paseo.agents[self.root]["workspaceId"] = bad_ws
            with self.subTest(root_ws=bad_ws), self.assertRaises(router.Blocked):
                run("reader", impl, f"{prefix}r2", self.sub_prompt)
        self.paseo.agents[self.root]["workspaceId"] = saved_ws

        for bad_ws in ("other-ws", ""):
            self.paseo.status_overrides[impl] = dict(
                status="idle",
                snapshot=dict(
                    id=impl,
                    model="gemini-example-impl",
                    parentAgentId=self.root,
                    workspaceId=bad_ws,
                    archived=False,
                ),
            )
            with self.subTest(impl_snap_ws=bad_ws), self.assertRaisesRegex(
                router.Blocked, "workspace|unavailable"
            ):
                self.run_cmd("reader", session=impl, task=f"{prefix}r2", prompt_file=self.sub_prompt)
        del self.paseo.status_overrides[impl]

    def test_blocks_disallowed_roles_reviews_ops_depth3_and_cross_workspace(self):
        impl, prefix, _ = self.make_impl("complex-implementer", task="TASK-NEG")
        disallowed = set(router.DEFAULT_ROUTES) - set(router.SUBDELEGATION_ROLES)
        for role in sorted(disallowed):
            extra = ("--frame", "f1") if role in router.REVIEWS else ()
            with self.subTest(role=role), self.assertRaisesRegex(router.Blocked, "leaf cannot delegate"):
                self.run_cmd(role, *extra, session=impl, task=f"{prefix}x", prompt_file=self.sub_prompt)
        with self.assertRaisesRegex(router.Blocked, "leaf cannot delegate"):
            self.run_cmd(
                "diff-review-agent",
                "--frame",
                "f1",
                session=impl,
                workspace="other-ws",
                task=f"{prefix}rev",
                prompt_file=self.sub_prompt,
            )
        with self.assertRaisesRegex(router.Blocked, "unavailable in requested workspace"):
            self.run_cmd(
                "reader",
                session=impl,
                workspace="other-ws",
                task=f"{prefix}r",
                prompt_file=self.sub_prompt,
            )
        for argv in (
            ["doctor", "--session", impl, "--workspace", "ws"],
            ["attach", self.root, "--session", impl, "--workspace", "ws"],
        ):
            with self.subTest(op=argv[0]), self.assertRaisesRegex(router.Blocked, "leaf cannot delegate"):
                router.Router(self.paseo, self.state, lambda: None, self.now).run(
                    cli.parser().parse_args(argv)
                )
        with self.assertRaisesRegex(router.Blocked, "conflicts"):
            self.run_cmd(
                "reader",
                session=self.root,
                task=f"{prefix}r",
                prompt_file=self.sub_prompt,
                env={"PASEO_AGENT_ID": impl},
            )

        for sub_role in sorted(router.SUBDELEGATION_ROLES):
            sub_task = f"{prefix}{sub_role.lower()}"
            sub_id = self.run_cmd(
                sub_role, session=impl, task=sub_task, prompt_file=self.sub_prompt
            )["agent"]
            sub_prefix = router.subtask_prefix("ws", sub_task, sub_id)
            with self.subTest(depth3=sub_role), self.assertRaisesRegex(
                router.Blocked, "leaf cannot delegate"
            ):
                self.run_cmd("reader", session=sub_id, task=f"{sub_prefix}r", prompt_file=self.sub_prompt)
            self.state["dispatchRecords"][sub_id]["depth"] = 1
            with self.subTest(tampered_depth=sub_role), self.assertRaises(router.Blocked):
                self.run_cmd("reader", session=sub_id, task=f"{sub_prefix}r", prompt_file=self.sub_prompt)
            self.state["dispatchRecords"][sub_id]["depth"] = 2

    def test_blocks_unverified_manual_pending_and_ambiguous_records(self):
        preview = self.run_cmd("implementer", "--dry-run", session=self.root, task="TASK-MANUAL")
        manual_impl = str(uuid4())
        self.paseo.agents[manual_impl] = dict(
            agentId=manual_impl,
            workspaceId="ws",
            status="idle",
            labels={**preview["labels"], router.REQUEST: "a" * 64},
            provider="antigravity",
            model="gemini-example-impl",
            parentAgentId=self.root,
        )
        prefix = router.subtask_prefix("ws", "TASK-MANUAL", manual_impl)
        with self.assertRaisesRegex(router.Blocked, "leaf cannot delegate"):
            self.run_cmd("reader", session=manual_impl, task=f"{prefix}r1", prompt_file=self.sub_prompt)
        self.prompt.write_text("Manual follow-up", encoding="utf-8")
        reused = self.run_cmd("implementer", session=self.root, task="TASK-MANUAL")
        self.assertEqual((reused["action"], reused["agent"]), ("reuse", manual_impl))
        self.assertNotIn(manual_impl, self.state.get("dispatchRecords", {}))
        with self.assertRaisesRegex(router.Blocked, "leaf cannot delegate"):
            self.run_cmd("reader", session=manual_impl, task=f"{prefix}r1", prompt_file=self.sub_prompt)
        self.prompt.write_text("Parent secret brief", encoding="utf-8")

        await_res = self.run_cmd("implementer", "--await-notify", session=self.root, task="TASK-SUB")
        sub_pending_impl = await_res["agent"]
        with self.assertRaisesRegex(router.Blocked, "leaf cannot delegate"):
            self.run_cmd(
                "reader",
                session=sub_pending_impl,
                task=f"{router.subtask_prefix('ws', 'TASK-SUB', sub_pending_impl)}r1",
                prompt_file=self.sub_prompt,
            )

        self.paseo.timeout = "send_agent_prompt"
        with self.assertRaisesRegex(router.Blocked, "outcome uncertain"):
            self.run_cmd("implementer", session=self.root, task="TASK-TO")
        self.paseo.timeout = None
        to_impl = self.state["tasks"][router.digest("ws", "TASK-TO")]["pending"]["choice"]["agent"]
        with self.assertRaisesRegex(router.Blocked, "leaf cannot delegate"):
            self.run_cmd(
                "reader",
                session=to_impl,
                task=f"{router.subtask_prefix('ws', 'TASK-TO', to_impl)}r1",
                prompt_file=self.sub_prompt,
            )

        impl, prefix, _ = self.make_impl("implementer", task="TASK-OK")
        orig_rec = copy.deepcopy(self.state["dispatchRecords"][impl])
        for label, mutate in (
            ("role-small", lambda r: r.__setitem__("role", "small-implementer")),
            ("wrong-ws", lambda r: r.__setitem__("workspace", "other-ws")),
            ("wrong-root", lambda r: r.__setitem__("root", self.other_ws_root)),
            ("wrong-task", lambda r: r.__setitem__("task", "TASK-OTHER")),
            ("wrong-taskKey", lambda r: r.__setitem__("taskKey", "b" * 64)),
            ("wrong-session", lambda r: r.__setitem__("session", "c" * 64)),
            ("depth-2", lambda r: r.__setitem__("depth", 2)),
            ("depth-bool", lambda r: r.__setitem__("depth", True)),
            ("status-pending", lambda r: r.__setitem__("status", "pending")),
            ("ambiguous", lambda r: r.__setitem__("ambiguous", True)),
            ("missing-request", lambda r: r["labels"].pop(router.REQUEST)),
            ("bad-request", lambda r: r["labels"].__setitem__(router.REQUEST, "not-hex")),
            ("wrong-scope", lambda r: r["labels"].__setitem__(router.SCOPE, "d" * 64)),
        ):
            self.state["dispatchRecords"][impl] = copy.deepcopy(orig_rec)
            mutate(self.state["dispatchRecords"][impl])
            with self.subTest(tamper=label), self.assertRaises(router.Blocked):
                self.run_cmd("reader", session=impl, task=f"{prefix}r1", prompt_file=self.sub_prompt)
        self.state["dispatchRecords"][impl] = copy.deepcopy(orig_rec)

        self.state["workers"].remove(impl)
        with self.assertRaisesRegex(router.Blocked, "verified dispatch receipt"):
            self.run_cmd("reader", session=impl, task=f"{prefix}r1", prompt_file=self.sub_prompt)
        self.state["workers"].append(impl)

        self.state["tasks"]["foreign-task"] = {
            "frames": {
                "foreign-scope": {
                    "completed": {
                        "r": {
                            "action": "reuse",
                            "profile": orig_rec["labels"][router.PROFILE],
                            "agent": impl,
                        }
                    }
                }
            }
        }
        with self.assertRaisesRegex(router.Blocked, "ambiguous across tasks"):
            self.run_cmd("reader", session=impl, task=f"{prefix}r1", prompt_file=self.sub_prompt)
        del self.state["tasks"]["foreign-task"]

        r = router.Router(self.paseo, self.state, lambda: None, self.now)
        r._record_dispatch(impl, {**copy.deepcopy(orig_rec), "creating": False, "task": "TASK-OTHER"})
        self.assertTrue(self.state["dispatchRecords"][impl]["ambiguous"])
        with self.assertRaisesRegex(router.Blocked, "ambiguous"):
            self.run_cmd("reader", session=impl, task=f"{prefix}r1", prompt_file=self.sub_prompt)
        self.state["dispatchRecords"][impl] = copy.deepcopy(orig_rec)

        self.state["tasks"][router.digest("ws", "TASK-OK")]["pending"] = {
            "stage": "send",
            "owner": self.root,
            "workspace": "ws",
            "choice": {"action": "reuse", "agent": impl},
        }
        with self.assertRaisesRegex(router.Blocked, "pending dispatch state"):
            self.run_cmd("reader", session=impl, task=f"{prefix}r1", prompt_file=self.sub_prompt)

    def test_blocks_chain_label_and_namespace_violations(self):
        impl, prefix, _ = self.make_impl("implementer", task="TASK-CHAIN")
        self.paseo.extra_agents = [dict(self.paseo.agents[self.root], workspaceId="other-ws")]
        with self.assertRaisesRegex(router.Blocked, "ambiguous"):
            self.run_cmd("reader", session=impl, task=f"{prefix}r1", prompt_file=self.sub_prompt)
        self.paseo.extra_agents = []

        for label, mutate in (
            ("root-closed", lambda: self.paseo.agents[self.root].__setitem__("status", "closed")),
            (
                "root-archived",
                lambda: self.paseo.agents[self.root].__setitem__("archivedAt", "2026-01-01T00:00:00Z"),
            ),
            (
                "root-pf-label",
                lambda: self.paseo.agents[self.root]["labels"].__setitem__(router.PROFILE, "Reader"),
            ),
            (
                "root-parent-label",
                lambda: self.paseo.agents[self.root]["labels"].__setitem__(
                    "paseo.parent-agent-id", self.other_ws_root
                ),
            ),
            (
                "root-parent",
                lambda: self.paseo.agents[self.root].__setitem__("parentAgentId", self.other_ws_root),
            ),
            ("root-cycle", lambda: self.paseo.agents[self.root].__setitem__("parentAgentId", impl)),
            ("root-in-workers", lambda: self.state["workers"].append(self.root)),
            ("impl-no-parent", lambda: self.paseo.agents[impl].__setitem__("parentAgentId", None)),
            (
                "impl-wrong-parent",
                lambda: self.paseo.agents[impl].__setitem__("parentAgentId", self.other_ws_root),
            ),
            (
                "impl-bad-parent-label",
                lambda: self.paseo.agents[impl]["labels"].__setitem__(
                    "paseo.parent-agent-id", self.other_ws_root
                ),
            ),
            (
                "impl-extra-pf-label",
                lambda: self.paseo.agents[impl]["labels"].__setitem__("paseo-flow-extra", "1"),
            ),
            ("impl-missing-req", lambda: self.paseo.agents[impl]["labels"].pop(router.REQUEST)),
        ):
            saved_root = copy.deepcopy(self.paseo.agents[self.root])
            saved_impl = copy.deepcopy(self.paseo.agents[impl])
            saved_workers = list(self.state["workers"])
            mutate()
            with self.subTest(case=label), self.assertRaises(router.Blocked):
                self.run_cmd("reader", session=impl, task=f"{prefix}r1", prompt_file=self.sub_prompt)
            self.paseo.agents[self.root] = saved_root
            self.paseo.agents[impl] = saved_impl
            self.state["workers"] = saved_workers

        bad_tasks = (
            "TASK-CHAIN",
            "TASK-OTHER/sub/0123456789ab/r1",
            "TASK-CHAIN/sub/0123456789ab/r1",
            prefix,
            f"{prefix}..",
            f"{prefix}a..b",
            f"{prefix}a/b",
            f"{prefix}a:b",
            f"{prefix}a b",
            f"{prefix}-a",
            f"{prefix}a-",
            f"{prefix}.a",
            f"{prefix}a.",
            f"{prefix}" + "a" * 65,
        )
        for bad_task in bad_tasks:
            with self.subTest(bad_task=bad_task):
                with self.assertRaisesRegex(router.Blocked, "delegated task must use prefix"):
                    self.run_cmd(
                        "reader", "--dry-run", session=impl, task=bad_task, prompt_file=self.sub_prompt
                    )
                with self.assertRaisesRegex(router.Blocked, "delegated task must use prefix"):
                    self.run_cmd("reader", session=impl, task=bad_task, prompt_file=self.sub_prompt)

    def test_extra_paseo_flow_label_on_create_blocked(self):
        def add_extra_label(aid, args):
            self.paseo.agents[aid]["labels"]["paseo-flow-extra"] = "bad"
            return {
                "agentId": aid,
                "workspaceId": args["workspaceId"],
                "parentAgentId": args["callerAgentId"],
            }

        self.paseo.create_override = add_extra_label
        with self.assertRaisesRegex(router.Blocked, "labels do not match"):
            self.run_cmd("implementer", session=self.root, task="TASK-EXTRA")
        self.assertEqual(self.paseo.steps("send_agent_prompt"), [])

    def test_revalidates_full_chain_and_record_right_before_send_and_after_sync(self):
        impl, prefix, _ = self.make_impl("implementer", task="TASK-TOCTOU")
        sub_id = self.run_cmd("reader", session=impl, task=f"{prefix}r1", prompt_file=self.sub_prompt)[
            "agent"
        ]
        sends_before = len(self.paseo.steps("send_agent_prompt"))

        def kill_root_after_sub_inspect(tool, args, res):
            if tool == "get_agent_status" and args["agentId"] == sub_id:
                self.paseo.agents[self.root]["status"] = "closed"

        self.sub_prompt.write_text("Should not send when root closes", encoding="utf-8")
        self.paseo.hook = kill_root_after_sub_inspect
        try:
            with self.assertRaisesRegex(router.Blocked, "root coordinator is not live"):
                self.run_cmd("reader", session=impl, task=f"{prefix}r1", prompt_file=self.sub_prompt)
        finally:
            self.paseo.hook = None
            self.paseo.agents[self.root]["status"] = "idle"
        self.assertEqual(len(self.paseo.steps("send_agent_prompt")), sends_before)

        def mark_ambiguous(tool, args, res):
            if tool == "get_agent_status" and args["agentId"] == sub_id:
                self.state["dispatchRecords"][impl]["ambiguous"] = True

        self.paseo.hook = mark_ambiguous
        try:
            with self.assertRaisesRegex(router.Blocked, "ambiguous"):
                self.run_cmd("reader", session=impl, task=f"{prefix}r1", prompt_file=self.sub_prompt)
        finally:
            self.paseo.hook = None
            self.state["dispatchRecords"][impl].pop("ambiguous", None)
        self.assertEqual(len(self.paseo.steps("send_agent_prompt")), sends_before)

        self.paseo.profiles["Reader"]["model"] = "vendor/reader-a-v2"
        self.paseo.agents[sub_id]["permissions"] = []
        self.paseo.status_overrides[sub_id] = dict(
            status="idle",
            snapshot=dict(
                id=sub_id,
                provider="pi",
                model="vendor/reader-a",
                status="idle",
                parentAgentId=impl,
                workspaceId="ws",
                archived=False,
                permissions=[],
            ),
        )

        def kill_root_on_sync(tool, args, res):
            if tool == "sync_model":
                self.paseo.agents[self.root]["status"] = "closed"
                self.paseo.status_overrides[sub_id]["snapshot"]["model"] = "vendor/reader-a-v2"

        self.paseo.hook = kill_root_on_sync
        try:
            with self.assertRaisesRegex(router.Blocked, "root coordinator is not live"):
                self.run_cmd("reader", session=impl, task=f"{prefix}r1", prompt_file=self.sub_prompt)
        finally:
            self.paseo.hook = None
        self.assertEqual(len(self.paseo.steps("sync_model")), 1)
        self.assertEqual(len(self.paseo.steps("send_agent_prompt")), sends_before)

    def test_role_prompt_change_invalidates_implementation_agent_delegation(self):
        impl, prefix, _ = self.make_impl("implementation-agent", task="TASK-RP")
        (self.root_dir / "implementation-agent.md").write_text(
            "---\nmodel: ignored\n---\nChanged body\n", encoding="utf-8"
        )
        with self.assertRaisesRegex(router.Blocked, "record mismatch"):
            self.run_cmd("reader", session=impl, task=f"{prefix}r1", prompt_file=self.sub_prompt)

    def test_blocks_untracked_unlabeled_caller_with_parent_via_list_inspect_or_label(self):
        for mode in ("list-only", "inspect-only", "label-only"):
            caller = str(uuid4())
            self.paseo.agents[caller] = dict(
                agentId=caller,
                workspaceId="ws",
                status="idle",
                labels=({"paseo.parent-agent-id": self.root} if mode == "label-only" else {}),
                provider="antigravity",
                model="gemini-example-impl",
                **({"parentAgentId": self.root} if mode == "list-only" else {}),
            )
            if mode == "inspect-only":
                self.paseo.status_overrides[caller] = dict(
                    status="idle",
                    snapshot=dict(
                        id=caller,
                        provider="antigravity",
                        model="gemini-example-impl",
                        status="idle",
                        parentAgentId=self.root,
                        workspaceId="ws",
                        archived=False,
                    ),
                )
            elif mode == "list-only":
                self.paseo.status_overrides[caller] = dict(
                    status="idle",
                    snapshot=dict(
                        id=caller,
                        provider="antigravity",
                        model="gemini-example-impl",
                        status="idle",
                        parentAgentId=None,
                        workspaceId="ws",
                        archived=False,
                    ),
                )
            for role, ws, extra in (
                ("diff-review-agent", "ws", ("--frame", "f1")),
                ("diff-review-agent", "other-ws", ("--frame", "f1")),
                ("reader", "ws", ()),
                ("Explore", "ws", ()),
                ("small-implementer", "ws", ()),
            ):
                with self.subTest(mode=mode, role=role, ws=ws):
                    with self.assertRaisesRegex(router.Blocked, "must not have a parent"):
                        self.run_cmd(
                            role,
                            *extra,
                            session=caller,
                            workspace=ws,
                            task="TASK-NONROOT",
                            prompt_file=self.sub_prompt,
                        )
            for argv in (
                ["doctor", "--session", caller, "--workspace", "ws"],
                ["attach", self.root, "--session", caller, "--workspace", "ws"],
            ):
                with self.subTest(mode=mode, op=argv[0]):
                    with self.assertRaisesRegex(router.Blocked, "must not have a parent"):
                        router.Router(self.paseo, self.state, lambda: None, self.now).run(
                            cli.parser().parse_args(argv)
                        )
            self.paseo.status_overrides.pop(caller, None)
        self.assertEqual(self.paseo.steps("create_agent"), [])
        self.assertEqual(self.paseo.steps("send_agent_prompt"), [])

    def test_unrecorded_and_ambiguous_warm_implementers_reuse_with_leaf_guard(self):
        preview = self.run_cmd("implementer", "--dry-run", session=self.root, task="TASK-MANUAL-2")
        self.assertNotIn(router.LEAF, preview["turnGuard"])
        unrecorded_id = str(uuid4())
        self.paseo.agents[unrecorded_id] = dict(
            agentId=unrecorded_id,
            workspaceId="ws",
            status="idle",
            labels={**preview["labels"], router.REQUEST: "a" * 64},
            provider="antigravity",
            model="gemini-example-impl",
            parentAgentId=self.root,
        )
        unrec_preview = self.run_cmd("implementer", "--dry-run", session=self.root, task="TASK-MANUAL-2")
        self.assertEqual((unrec_preview["action"], unrec_preview["agent"]), ("reuse", unrecorded_id))
        self.assertTrue(unrec_preview["turnGuard"].startswith(router.LEAF))
        self.assertNotIn("Bounded two-level delegation", unrec_preview["turnGuard"])

        self.prompt.write_text("Unrecorded follow-up", encoding="utf-8")
        unrec_reuse = self.run_cmd("implementer", session=self.root, task="TASK-MANUAL-2")
        self.assertEqual((unrec_reuse["action"], unrec_reuse["agent"]), ("reuse", unrecorded_id))
        unrec_sent = self.paseo.steps("send_agent_prompt")[-1]["prompt"]
        self.assertTrue(unrec_sent.startswith(f"Unrecorded follow-up\n\n{router.LEAF}"))
        self.assertNotIn("Bounded two-level delegation", unrec_sent)
        self.assertNotIn(unrecorded_id, self.state.get("dispatchRecords", {}))
        with self.assertRaisesRegex(router.Blocked, "leaf cannot delegate"):
            self.run_cmd(
                "reader",
                session=unrecorded_id,
                task=f"{router.subtask_prefix('ws', 'TASK-MANUAL-2', unrecorded_id)}r1",
                prompt_file=self.sub_prompt,
            )

        self.prompt.write_text("Parent secret brief", encoding="utf-8")
        impl, prefix, _ = self.make_impl("implementer", task="TASK-CAP")
        self.assertNotIn(router.LEAF, self.paseo.steps("send_agent_prompt")[-1]["prompt"])
        self.prompt.write_text("Capable follow-up", encoding="utf-8")
        cap_preview = self.run_cmd("implementer", "--dry-run", session=self.root, task="TASK-CAP")
        self.assertEqual((cap_preview["action"], cap_preview["agent"]), ("reuse", impl))
        self.assertNotIn(router.LEAF, cap_preview["turnGuard"])
        self.assertIn(prefix, cap_preview["turnGuard"])

        self.paseo.timeout = "send_agent_prompt"
        with self.assertRaisesRegex(router.Blocked, "outcome uncertain"):
            self.run_cmd("implementer", session=self.root, task="TASK-CAP")
        self.paseo.timeout = None
        cap_retry = self.run_cmd(
            "implementer", "--confirmed-not-sent", session=self.root, task="TASK-CAP"
        )
        self.assertEqual((cap_retry["action"], cap_retry["agent"]), ("reuse", impl))
        cap_sent = self.paseo.steps("send_agent_prompt")[-1]["prompt"]
        self.assertNotIn(router.LEAF, cap_sent)
        self.assertIn(prefix, cap_sent)

        self.state["dispatchRecords"][impl]["ambiguous"] = True
        self.prompt.write_text("Ambiguous follow-up", encoding="utf-8")
        amb_preview = self.run_cmd("implementer", "--dry-run", session=self.root, task="TASK-CAP")
        self.assertEqual((amb_preview["action"], amb_preview["agent"]), ("reuse", impl))
        self.assertTrue(amb_preview["turnGuard"].startswith(router.LEAF))
        self.assertNotIn(prefix, amb_preview["turnGuard"])
        amb_reuse = self.run_cmd("implementer", session=self.root, task="TASK-CAP")
        self.assertEqual((amb_reuse["action"], amb_reuse["agent"]), ("reuse", impl))
        amb_sent = self.paseo.steps("send_agent_prompt")[-1]["prompt"]
        self.assertTrue(amb_sent.startswith(f"Ambiguous follow-up\n\n{router.LEAF}"))
        self.assertNotIn(prefix, amb_sent)
        with self.assertRaisesRegex(router.Blocked, "ambiguous"):
            self.run_cmd("reader", session=impl, task=f"{prefix}r1", prompt_file=self.sub_prompt)

    def test_default_home_aliases_use_owning_journal_without_merging(self):
        impl, prefix, _ = self.make_impl()
        directory = self.root_dir / "routing"
        directory.mkdir(mode=0o700)
        default = str(Path.home() / ".paseo")
        implicit, explicit = [directory / (router.digest(None, h) + ".json") for h in (None, default)]

        def dispatch(home, host=None):
            env = {"PASEO_AGENT_ID": impl}
            if home:
                env["PASEO_HOME"] = home
            if host:
                env["PASEO_HOST"] = host
            args = cli.parser().parse_args(
                [
                    "dispatch",
                    "reader",
                    "--workspace",
                    "ws",
                    "--task",
                    prefix + "lookup",
                    "--prompt-file",
                    str(self.sub_prompt),
                ]
            )
            with patch.dict(os.environ, env, clear=True), patch.object(
                paseo_transport, "call", self.paseo
            ):
                return router.entry(args, self.root_dir, cli.private_directory)[0]

        implicit.write_text(json.dumps(self.state), encoding="utf-8")
        untouched = '{"tasks":{"other":{"pending":{"stage":"send"}}}}'
        explicit.write_text(untouched, encoding="utf-8")
        self.assertFalse(dispatch("/different/home")["ok"])
        self.assertFalse(dispatch(default, "different-host")["ok"])
        result = dispatch(default)
        self.assertTrue(result["ok"], result)
        self.assertEqual(explicit.read_text(encoding="utf-8"), untouched)
        self.assertIn(result["agent"], json.loads(implicit.read_text(encoding="utf-8"))["workers"])
        explicit.write_text(implicit.read_text(encoding="utf-8"), encoding="utf-8")
        self.sub_prompt.write_text("second lookup", encoding="utf-8")
        self.assertFalse(dispatch(default)["ok"])
        implicit.write_text(untouched, encoding="utf-8")
        self.assertEqual(dispatch(None)["action"], "reuse")
        self.assertEqual(implicit.read_text(encoding="utf-8"), untouched)


if __name__ == "__main__":
    unittest.main()
