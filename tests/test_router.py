"""Routing policy and cross-workspace tests using in-memory fakes."""

import contextlib
from dataclasses import replace
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from paseo_flow import cli, router


class Paseo:
    def __init__(self):
        self.calls = []
        self.profiles = {}
        self.usage = {}
        self.agents = {}
        self.timeout = None
        self.create_override = None
        self.status_overrides = {}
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
        if tool == "list_agents":
            return {"agents": list(self.agents.values())}
        if tool == "get_agent_status":
            if args["agentId"] in self.status_overrides:
                return self.status_overrides[args["agentId"]]
            agent = self.agents[args["agentId"]]
            res = dict(
                status=agent["status"],
                snapshot=dict(
                    id=agent["agentId"],
                    model=agent.get("model"),
                    parentAgentId=agent.get("parentAgentId"),
                ),
            )
            if self.hook is not None:
                self.hook(tool, args, res)
            return res
        if tool == "is_subscribed":
            return getattr(self, "subscribed", False)
        if tool == "create_agent":
            agent_id = f"agent-{len(self.agents) + 1}"
            self.agents[agent_id] = dict(
                agentId=agent_id,
                workspaceId=args["workspaceId"],
                status="idle",
                labels=args["labels"],
                model=args["provider"].split("/", 1)[1],
                parentAgentId=args.get("callerAgentId"),
            )
            if self.create_override is not None:
                return self.create_override(agent_id, args)
            return {"agentId": agent_id}
        if tool == "send_agent_prompt":
            return {"success": True, "deliveryStatus": getattr(self, "delivery_status", "queued")}
        raise AssertionError(tool)

    def steps(self, name):
        return [args for tool, args in self.calls if tool == name]


class RoutingTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.prompt = self.root / "prompt"
        self.prompt.write_text("Original private brief", encoding="utf-8")
        self.full = self.root / "full"
        self.full.write_text("Full review scope", encoding="utf-8")
        self.config = self.root / "config.json"
        self.role_file = self.root / "diff-review-agent.md"
        self.role_file.write_text("---\nmodel: ignored\n---\nExact role body\n", encoding="utf-8")
        self.paseo = Paseo()
        self.state = {}
        self.now = 5000
        self.paseo.add("Reader", "pi", "vendor/reader-a")
        self.paseo.add("Fallback Reader", "pi", "vendor/reader-b")
        self.paseo.add("Implementer", "antigravity", "gemini-example-impl", modeId="full-access")
        self.paseo.add(
            "Reviewer",
            "codex",
            "model-review-a",
            modeId="auto-review",
            thinkingOptionId="high",
            options={"fast_mode": True},
            systemPrompt="default",
        )
        self.paseo.add("Fallback Reviewer", "alt-provider", "model-review-b", modeId="bypass")
        (self.root / "Explore.md").write_text("---\nmodel: ignored\n---\nRead role body\n", encoding="utf-8")
        self.caller = "00000000-0000-4000-8000-000000000001"
        self.paseo.agents[self.caller] = dict(
            agentId=self.caller, workspaceId="ws", status="idle", labels={}, model="gemini-example-impl"
        )
        for swap in (
            patch.object(router, "CONFIG_DIR", self.root),
            patch.object(router, "ROLE_DIR", self.root),
            patch.object(router, "PASEO_CONFIG", self.config),
            patch.dict(os.environ, {}, clear=True),
        ):
            swap.start()
            self.addCleanup(swap.stop)

    def route(self, role, *extra, command="dispatch", session=None, workspace="ws", task="task", policy=None):
        if session is None:
            session = self.caller if command == "dispatch" else "s"
        flags = ["--workspace", workspace, "--task", task]
        if command in ("dispatch", "recover"):
            flags += ["--prompt-file", str(self.prompt)]
        args = cli.parser().parse_args([command, role, "--session", session, *flags, *extra])
        return router.Router(self.paseo, self.state, lambda: None, self.now, policy=policy).run(args)

    def select(self, role, *extra, **kwargs):
        return self.route(role, *extra, command="select-profile", **kwargs)

    def review(self, *extra, **kwargs):
        return self.route("diff-review-agent", "--frame", "branch:frame-1", *extra, **kwargs)

    def test_profile_cache_is_per_session_and_expires(self):
        self.select("reader")
        self.select("reader")
        self.assertEqual(len(self.paseo.steps("list_profiles")), 1)
        self.select("reader", session="new")
        self.select("reader", "--refresh")
        self.now += router.TTL
        self.select("reader")
        self.assertEqual(len(self.paseo.steps("list_profiles")), 4)

    def test_tight_or_stale_selected_tier_refreshes_once(self):
        profile = self.paseo.profiles["Reader"]
        profile["usageReportIds"] = ["acct"]
        self.paseo.usage["acct"] = dict(status="available", stale=False, windows=[dict(usedPct=75)])
        self.assertEqual(self.select("reader")["profile"], "Reader")
        self.assertEqual(self.select("reader")["profile"], "Reader")
        self.assertEqual(len(self.paseo.steps("list_profiles")), 2)
        self.paseo.usage["acct"]["stale"] = True
        self.assertEqual(self.select("reader", "--refresh")["profile"], "Fallback Reader")
        self.assertEqual(len(self.paseo.steps("list_profiles")), 3)

    def test_exhaustion_in_any_applicable_window_and_provider_availability(self):
        self.paseo.profiles["Reader"]["usageReportIds"] = ["acct"]
        self.paseo.usage["acct"] = dict(
            status="available", stale=False, windows=[dict(usedPct=1), dict(usedPct=100)]
        )
        self.assertTrue(self.select("reader")["fallback"])
        self.paseo.profiles["Fallback Reader"]["available"] = False
        with self.assertRaisesRegex(router.Blocked, "Reader=quota,Fallback Reader=unavailable"):
            self.select("reader", "--refresh")

    def test_antigravity_uses_only_the_applicable_windows(self):
        self.paseo.profiles["Implementer"]["usageReportIds"] = ["acct"]
        self.paseo.usage["acct"] = dict(
            status="available",
            stale=False,
            windows=[dict(id="gemini-5h", usedPct=4), dict(id="3p-weekly", usedPct=100)],
        )
        self.assertEqual(self.select("implementer")["profile"], "Implementer")

    def test_custom_routes_and_dry_run_preserve_guards(self):
        self.paseo.add("Extra Reader", "pi", "vendor/alt-reader")
        config = self.root / "routes.json"
        config.write_text(json.dumps({"reader": ["Extra Reader", "Reader"]}), encoding="utf-8")
        result = self.route("reader", "--dry-run", "--refresh")
        self.assertEqual(result["profile"], "Extra Reader")
        self.assertTrue(result["dry_run"])
        self.assertEqual(self.paseo.steps("create_agent"), [])
        self.assertEqual(self.state["tasks"], {})
        config.write_text(json.dumps({"reader": ["Extra Reader", "Extra Reader"]}), encoding="utf-8")
        with self.assertRaisesRegex(router.Blocked, "unique"):
            self.select("reader")

    def test_ui_suffixes_append_for_matching_named_roles_and_tiers(self):
        self.paseo.add("Reader - UI", "pi", "vendor/alt-reader")
        self.paseo.add("Fallback Reviewer - UI", "pi", "vendor/alt-reader")
        self.paseo.add("Complex Implementer - UI", "pi", "vendor/alt-reader")
        self.assertEqual(self.select("Explore")["profile"], "Reader")
        self.assertEqual(self.select("complex-implementer")["profile"], "Implementer")
        for name in ("Reader", "Fallback Reader", "Implementer", "Reviewer", "Fallback Reviewer"):
            self.paseo.profiles[name]["available"] = False
        self.assertEqual(self.select("Explore", "--refresh")["profile"], "Reader - UI")
        self.assertEqual(self.select("complex-implementer")["profile"], "Complex Implementer - UI")
        with self.assertRaisesRegex(router.Blocked, "no eligible"):
            self.select("implementer")
        self.assertEqual(self.review("--dry-run")["profile"], "Fallback Reviewer - UI")
        self.assertEqual(self.paseo.steps("create_agent"), [])

    def test_note_priority_supports_named_roles_and_quota_checks_in_dry_run(self):
        early = self.paseo.add(
            "Preferred in UI",
            "pi",
            "vendor/alt-reader",
            notes="Explanation\npaseo-flow: role=reader priority=10 usage=pi",
        )
        early["usageReportIds"] = ["pi-quota"]
        self.paseo.usage["pi-quota"] = dict(
            status="available", stale=False, windows=[dict(usedPct=100)]
        )
        self.paseo.add("Reader - Prioritized", "pi", "vendor/alt-reader", notes="paseo-flow: priority=20")
        self.paseo.add("Named fallback", "pi", "vendor/alt-reader", notes="paseo-flow: role=reader")
        result = self.route("Explore", "--dry-run")
        self.assertEqual(result["profile"], "Reader - Prioritized")
        self.assertTrue(result["dry_run"])
        self.assertEqual(self.paseo.steps("create_agent"), [])
        self.paseo.usage["pi-quota"]["windows"][0]["usedPct"] = 1
        self.assertEqual(self.select("reader", "--refresh")["profile"], "Preferred in UI")
        for name in ("Preferred in UI", "Reader - Prioritized", "Reader", "Fallback Reader"):
            self.paseo.profiles[name]["available"] = False
        self.assertEqual(self.select("reader", "--refresh")["profile"], "Named fallback")

    def test_unknown_embedded_and_invalid_notes_do_not_route(self):
        self.paseo.add(
            "Reader - Unknown Role", "pi", "vendor/alt-reader", notes="paseo-flow: role=readerr priority=1"
        )
        self.paseo.add(
            "Inline sentence",
            "pi",
            "vendor/alt-reader",
            notes="Example paseo-flow: role=reader priority=1",
        )
        self.paseo.add("Reader - Invalid", "pi", "vendor/alt-reader", notes="paseo-flow: priority=bad")
        self.assertEqual(self.select("reader")["profile"], "Reader")
        self.paseo.profiles["Reader"]["notes"] = "paseo-flow: role=readerr"
        self.assertEqual(self.select("reader", "--refresh")["profile"], "Fallback Reader")

    def test_review_respects_paseo_profile_priority_even_on_same_provider(self):
        self.paseo.add(
            "Reviewer - Same Provider",
            "codex",
            "model-review-same",
            notes="paseo-flow: role=reviewer priority=1",
        )
        result = self.review("--dry-run")
        self.assertEqual(result["profile"], "Reviewer - Same Provider")
        self.assertEqual(self.paseo.steps("create_agent"), [])

    def test_explicit_override_wins_over_ui_priority_on_launch_and_warm_reuse(self):
        self.paseo.add(
            "UI review helper", "pi", "vendor/alt-reader", notes="paseo-flow: role=reader priority=1"
        )
        first = self.route("reader")
        self.assertEqual(first["profile"], "UI review helper")
        (self.root / "routes.json").write_text(json.dumps({"reader": ["Reader"]}), encoding="utf-8")
        self.prompt.write_text("A follow-up with an explicit route", encoding="utf-8")
        choice = self.route("reader", "--dry-run")
        self.assertEqual((choice["action"], choice["profile"]), ("create", "Reader"))
        self.assertEqual(len(self.paseo.steps("send_agent_prompt")), 1)

    def test_cold_cache_refreshes_on_mtime_size_usage_change_and_old_notes_schema(self):
        self.config.write_text("{}", encoding="utf-8")
        self.select("reader")
        self.paseo.add("UI Reader", "pi", "vendor/alt-reader", notes="paseo-flow: role=reader priority=1")
        initial = self.config.stat()
        os.utime(self.config, ns=(initial.st_atime_ns, initial.st_mtime_ns + 1_000_000_000))
        self.assertEqual(self.select("reader")["profile"], "UI Reader")

        previous = self.config.stat()
        self.config.write_text('{"agentProfiles":[]}', encoding="utf-8")
        os.utime(self.config, ns=(previous.st_atime_ns, previous.st_mtime_ns))
        self.paseo.profiles["UI Reader"]["notes"] = "paseo-flow: role=reader priority=100"
        self.state = json.loads(json.dumps(self.state))
        self.assertEqual(self.select("reader")["profile"], "Reader")

        usage_path = self.root / "usage-sources.json"
        usage_path.write_text("{}", encoding="utf-8")
        self.assertEqual(self.select("reader")["profile"], "Reader")

        cache = next(iter(self.state["sessions"].values()))["profiles"]
        for profile in cache["snapshot"]["profiles"]:
            del profile["notes"]
        self.paseo.profiles["UI Reader"]["notes"] = "paseo-flow: role=reader priority=1"
        self.assertEqual(self.select("reader")["profile"], "UI Reader")
        self.assertEqual(len(self.paseo.steps("list_profiles")), 5)

    def test_note_only_resident_reuses_without_loading_profiles_even_after_config_edit(self):
        self.paseo.add("Saved in UI", "pi", "vendor/alt-reader", notes="paseo-flow: role=reader priority=1")
        first = self.route("Explore")
        self.assertEqual(first["profile"], "Saved in UI")
        launch = self.paseo.steps("create_agent")[0]["settings"]["systemPrompt"]
        self.assertTrue(launch.endswith("\n\nRead role body"))
        self.assertIn(router.READ_ONLY, launch)
        self.config.write_text("{}", encoding="utf-8")
        del next(iter(self.state["sessions"].values()))["profiles"]
        self.prompt.write_text("Follow-up in same scope", encoding="utf-8")
        result = self.route("Explore")
        self.assertEqual((result["action"], result["agent"]), ("reuse", first["agent"]))
        self.assertEqual(len(self.paseo.steps("list_profiles")), 1)

    def test_ui_route_reordering_does_not_repeat_a_quota_fallback_request(self):
        self.paseo.add("UI Reader", "pi", "vendor/alt-reader", notes="paseo-flow: role=reader priority=20")
        original = self.route("reader", "--quota-failed", "UI Reader")
        self.paseo.profiles["Reader"]["available"] = False
        self.paseo.profiles["UI Reader"]["notes"] = "paseo-flow: role=reader priority=150"
        self.select("reader", "--refresh")
        duplicate = self.route("reader", "--quota-failed", "UI Reader")
        self.assertEqual((duplicate["action"], duplicate["agent"]), ("already-sent", original["agent"]))
        self.assertEqual(len(self.paseo.steps("create_agent")), 1)

    def test_confirmed_reader_quota_falls_back_without_reusing_primary(self):
        first = self.route("reader")
        other = self.route("reader", "--quota-failed", "Reader")
        self.assertEqual(other["profile"], "Fallback Reader")
        self.assertEqual(
            [s["agentId"] for s in self.paseo.steps("send_agent_prompt")],
            [first["agent"], other["agent"]],
        )

    def test_behavior_and_delivery_ack_on_running_reuse(self):
        first = self.route("reader")
        self.assertEqual(self.paseo.steps("send_agent_prompt")[0]["activeTurnBehavior"], "steer")
        self.assertEqual(self.paseo.steps("send_agent_prompt")[0]["callerAgentId"], self.caller)
        self.assertEqual(first["deliveryStatus"], "queued")  # Trust the daemon, not the requested mode.

        self.paseo.agents[first["agent"]]["status"] = "running"
        self.prompt.write_text("First follow-up", encoding="utf-8")
        queued = self.route("reader", "--behavior", "queue")
        self.assertEqual((queued["action"], queued["agent"], queued["deliveryStatus"]),
                         ("reuse", first["agent"], "queued"))
        duplicate = self.route("reader", "--behavior", "steer")
        self.assertEqual((duplicate["action"], duplicate["deliveryStatus"]), ("already-sent", "queued"))

        self.paseo.delivery_status = "sent"
        self.prompt.write_text("Second follow-up", encoding="utf-8")
        steered = self.route("reader")
        self.assertEqual((steered["action"], steered["agent"], steered["deliveryStatus"]),
                         ("reuse", first["agent"], "sent"))
        self.assertEqual([s["activeTurnBehavior"] for s in self.paseo.steps("send_agent_prompt")],
                         ["steer", "queue", "steer"])

    def test_legacy_completed_receipt_deduplicates_without_delivery_status(self):
        first = self.route("reader")
        task, = self.state["tasks"].values()
        frame, = task["frames"].values()
        receipt, = frame["completed"].values()
        del receipt["deliveryStatus"]

        for flags in ((), ("--behavior", "queue")):
            with self.subTest(flags=flags):
                duplicate = self.route("reader", *flags)
                self.assertEqual((duplicate["action"], duplicate["agent"]), ("already-sent", first["agent"]))
                self.assertNotIn("deliveryStatus", duplicate)
        self.assertEqual(len(self.paseo.steps("send_agent_prompt")), 1)

    def test_reporting_policy_for_implementation_variants_on_create_and_reuse(self):
        reporting = router.IMPLEMENTER_REPORTING_POLICY
        self.paseo.profiles["Implementer"]["systemPrompt"] = f"Profile guidance\n\n{reporting}"
        for role in ("implementer", "implementation-agent", "fast-implementer",
                     "small-implementer", "complex-implementer"):
            with self.subTest(role=role):
                self.prompt.write_text("Implement the requested change.", encoding="utf-8")
                first = self.route(role, task=role)
                initial = self.paseo.steps("send_agent_prompt")[-1]["prompt"]
                self.assertEqual(initial.splitlines()[0], "Implement the requested change.")
                launch = self.paseo.steps("create_agent")[-1]["settings"]["systemPrompt"]
                self.assertIn("Profile guidance", launch)
                self.assertEqual(launch.count(reporting), 1)
                self.assertIn("approve permission requests.", launch)
                self.assertNotIn(reporting, initial)
                if role in router.DELEGATING_IMPLEMENTERS:
                    prefix = router.subtask_prefix("ws", role, first["agent"])
                    self.assertIn(prefix, initial)
                    self.assertIn(first["agent"], initial)
                    self.assertNotIn(prefix, launch)
                    self.assertIn("dispatch <role>", launch)
                    self.assertNotIn("dispatch <role>", initial)
                self.assertEqual(initial.count("Implement the requested change."), 1)

                self.paseo.agents[first["agent"]]["status"] = "running"
                headline = "TASK-42｜修復重試"
                body = "User explicitly requests a progress report.\n  Preserve this indentation.\n"
                self.prompt.write_text(f"\n{headline}\n{body}", encoding="utf-8")
                followup = self.route(role, task=role)
                self.assertEqual((followup["action"], followup["agent"]), ("reuse", first["agent"]))
                updated = self.paseo.steps("send_agent_prompt")[-1]["prompt"]
                self.assertNotIn(reporting, updated)
                self.assertEqual(updated.splitlines()[0], headline)
                self.assertEqual(updated.count(headline), 1)
                self.assertTrue(updated.endswith(body))
                self.assertNotIn(headline, json.dumps([followup, self.state], ensure_ascii=False))

    def test_read_only_headlines_keep_the_role_guard_without_reporting_policy(self):
        self.paseo.add("Advisor", "codex", "advisor-model")
        for role in ("reader", "Explore", "reviewer", "diff-review-agent", "advisor", "plan-check-agent"):
            with self.subTest(role=role):
                flags = ("--frame", f"{role}-frame") if role in router.REVIEWS else ()
                headline = f"TASK-42｜Brief for {role}"
                body = "Verify the current assignment.\n  detail: keep indentation\n"
                self.prompt.write_text(f"{headline}\n{body}", encoding="utf-8")
                self.route(role, *flags, task=role)
                launch = self.paseo.steps("create_agent")[-1]["settings"]["systemPrompt"]
                self.assertIn(router.LEAF, launch)
                self.assertIn(router.READ_ONLY, launch)
                self.assertNotIn(router.IMPLEMENTER_REPORTING_POLICY, launch)
                sent = self.paseo.steps("send_agent_prompt")[-1]["prompt"]
                self.assertEqual(sent, f"{headline}\n\n{body}")

    def test_reporting_policy_is_not_added_twice_to_the_same_brief(self):
        prompt = f"{router.IMPLEMENTER_REPORTING_POLICY}\n\nDo not change the supplied brief."
        self.prompt.write_text(prompt, encoding="utf-8")
        self.route("implementer")
        sent = self.paseo.steps("send_agent_prompt")[-1]["prompt"]
        launch = self.paseo.steps("create_agent")[-1]["settings"]["systemPrompt"]
        self.assertEqual(launch.count(router.IMPLEMENTER_REPORTING_POLICY), 1)
        self.assertNotIn(router.IMPLEMENTER_REPORTING_POLICY, sent)
        self.assertEqual(sent.splitlines()[0], "Do not change the supplied brief.")
        self.assertEqual(sent.count("Do not change the supplied brief."), 1)

    def test_launch_read_only_rule_is_not_satisfied_by_examples(self):
        rule = router.READ_ONLY
        self.paseo.profiles["Reviewer"]["systemPrompt"] = (
            f"Example of an obsolete instruction: “{rule}”\n\n"
            f"> {rule}\n\nExample:\n\n{rule}\n\n"
            f"```md\n\n{rule}\n\n```\n\n<pre>\n\n{rule}\n\n</pre>"
        )
        self.review()
        launch = self.paseo.steps("create_agent")[-1]["settings"]["systemPrompt"]
        self.assertTrue(launch.startswith(f"{router.LEAF}\n\n{rule}\n\n"))

    def test_outer_fence_with_nested_markers_cannot_supply_launch_rules(self):
        rule = router.READ_ONLY
        for fence, marker in (("```", "> ```"), ("```", "- ```"), ("~~~~", "1. ~~~~")):
            with self.subTest(marker=marker):
                example = f"{fence}md\n{marker}\n\n{rule}\n\n{fence}"
                self.config.write_text(json.dumps({"testMarker": marker}), encoding="utf-8")
                self.paseo.profiles["Reviewer"]["systemPrompt"] = example
                child = self.review("--refresh", task=marker)["agent"]
                launch = self.paseo.steps("create_agent")[-1]["settings"]["systemPrompt"]
                self.assertIn(example, launch)
                self.assertEqual(launch.count(rule), 2)
                self.assertIn("launchRules", self.state["dispatchRecords"][child])

    def test_html_and_markdown_policy_data_are_opaque_in_body_and_turn(self):
        reporting = router.IMPLEMENTER_REPORTING_POLICY
        for opening, closing in (
            ("<blockquote>", "</blockquote>"),
            ('<DIV class="example">', "</DIV>"),
            ("```md\n> ```", "```"),
        ):
            with self.subTest(opening=opening):
                data = f"{opening}\n\n{reporting}\n\n{closing}\n"
                prompt = f"TASK-42｜Check the example\n{data}"
                resident = router.ResidentPolicy(
                    roles=frozenset({"implementer"}), scope_role="resident-implementer",
                    profile_name="Implementer", normalize_task=lambda task: task,
                    reject_non_resident_task=lambda task: None, find_candidate=None, lock_name=None,
                    turn_prompt=lambda role: (data, None),
                )
                policy = replace(router.DEFAULT_POLICY, resident=resident, split_guard_fn=lambda *a, **k: (
                    router.LEAF, data,
                ))
                args = cli.parser().parse_args(["dispatch", "implementer", "--workspace", "ws", "--task", "task"])
                brief = router.build_brief(args, False, prompt, None, True, policy=policy)
                self.assertTrue(brief.endswith(data))
                self.assertEqual(brief.count(data), 3)
                self.assertEqual(brief.count(reporting), 4)

    def test_only_known_profile_prefix_and_plain_legacy_policy_are_deduplicated(self):
        reporting = router.IMPLEMENTER_REPORTING_POLICY
        example = f"<blockquote>\n\n{reporting}\n\n</blockquote>"
        static = f"{reporting}\n\n{router.LEAF}"
        for profile_text, expected_profile in (
            (f"{static}\n\n{example}", example),
            (f"Plain profile guidance\n\n{reporting}", "Plain profile guidance"),
            (f"1. Example\n\n{reporting}", f"1. Example\n\n{reporting}"),
        ):
            with self.subTest(profile=profile_text):
                override = f"Role reference\n\n{example}"
                settings = router.launch_settings({"systemPrompt": profile_text}, override, static=static)
                self.assertEqual(settings["systemPrompt"], f"{static}\n\n{expected_profile}\n\n{override}")

    def test_launch_proof_requires_effective_composed_rules(self):
        rule = router.READ_ONLY
        profile_text = f"Unfinished example\n\n~~~md\n\n{rule}"
        self.paseo.profiles["Reader"]["systemPrompt"] = profile_text
        first = self.route("reader", task="plain")
        launch = self.paseo.steps("create_agent")[-1]["settings"]["systemPrompt"]
        self.assertTrue(launch.startswith(f"{router.LEAF}\n\n{rule}\n\n"))
        self.assertTrue(launch.endswith(profile_text))
        self.assertIn("launchRules", self.state["dispatchRecords"][first["agent"]])

        policy = replace(router.DEFAULT_POLICY, split_guard_fn=lambda *args, **kw: (
            f"```md\n\n{rule}\n\n```", "Preserve the turn instructions.",
        ))
        second = self.route("reader", task="unverifiable", policy=policy)
        self.assertNotIn("launchRules", self.state["dispatchRecords"][second["agent"]])
        sent = self.paseo.steps("send_agent_prompt")[-1]["prompt"]
        self.assertIn(rule, sent)
        self.assertIn("Preserve the turn instructions.", sent)

    def test_reporting_policy_preserves_code_fences_in_source_and_turn_text(self):
        reporting = router.IMPLEMENTER_REPORTING_POLICY
        example = f"```md\n\n{reporting}\n\n```"
        profile_text = f"{reporting}\n\nProfile example\n\n{example}"
        override_text = f"Role example\n\n{example}"
        self.paseo.profiles["Implementer"]["systemPrompt"] = profile_text
        (self.root / "implementer.md").write_text(override_text, encoding="utf-8")
        self.prompt.write_text(f"Check the examples\n\n{example}\n", encoding="utf-8")
        resident = router.ResidentPolicy(
            roles=frozenset({"implementer"}), scope_role="resident-implementer",
            profile_name="Implementer", normalize_task=lambda task: task,
            reject_non_resident_task=lambda task: None, find_candidate=None, lock_name=None,
            turn_prompt=lambda role: (f"Turn example\n\n{example}", None),
        )
        policy = replace(router.DEFAULT_POLICY, resident=resident)
        args = cli.parser().parse_args(["dispatch", "implementer", "--workspace", "ws", "--task", "task"])
        brief = router.build_brief(args, False, f"Check the examples\n\n{example}\n", None, True, policy=policy)
        self.route("implementer")
        launch = self.paseo.steps("create_agent")[-1]["settings"]["systemPrompt"]
        sent = self.paseo.steps("send_agent_prompt")[-1]["prompt"]
        with self.subTest(source="launch"):
            self.assertEqual(launch.count(example), 2)
            self.assertEqual(launch.count(reporting), 3)
            self.assertIn(override_text, launch)
        with self.subTest(source="body"):
            self.assertTrue(sent.endswith(f"{example}\n"))
        with self.subTest(source="turn"):
            self.assertIn(f"Turn example\n\n{example}", brief)
            self.assertTrue(brief.endswith(f"{example}\n"))

    def test_launch_proof_requires_complete_creation_record(self):
        first = self.route("reader")
        child = first["agent"]
        records = self.state["dispatchRecords"]
        original = records[child]
        for field, value in (
            ("labels", {k: v for k, v in original["labels"].items() if k != router.REQUEST}),
            ("labels", {**original["labels"], router.REQUEST: "conflicting-attempt"}),
            ("root", "conflicting-root"), ("session", None), ("task", "conflicting-task"),
            ("taskKey", None), ("agent", "conflicting-agent"), ("depth", True),
        ):
            with self.subTest(field=field, value=value):
                records[child] = {**original, field: value}
                if value is None:
                    del records[child][field]
                self.prompt.write_text(f"Verify {field}: {value}", encoding="utf-8")
                followup = self.route("reader")
                self.assertEqual((followup["action"], followup["agent"]), ("reuse", child))
                self.assertIn(router.READ_ONLY, self.paseo.steps("send_agent_prompt")[-1]["prompt"])

    def test_review_deduplicates_plain_standalone_headline(self):
        self.prompt.write_text("Review the changes\n\nCheck the assertions.\n", encoding="utf-8")
        self.review()
        sent = self.paseo.steps("send_agent_prompt")[-1]["prompt"]
        self.assertEqual(sent, "Review the changes\n\nCheck the assertions.\n")
        for frame in ("Frame: locked\n\nCheck the assertions.\n", "1. Review\n\nCheck the assertions.\n"):
            with self.subTest(frame=frame):
                self.prompt.write_text(frame, encoding="utf-8")
                self.review(task=frame.splitlines()[0])
                self.assertTrue(self.paseo.steps("send_agent_prompt")[-1]["prompt"].endswith(frame))

    def test_unmanaged_profile_prompt_handles_mixed_line_endings_and_stray_cr(self):
        leaf = router.LEAF
        read_only = router.READ_ONLY
        reporting = router.IMPLEMENTER_REPORTING_POLICY
        cases = [
            (leaf + "\r\n\nProfile guidance", leaf, "Profile guidance"),
            (leaf + "\n\r\nProfile guidance", leaf, "Profile guidance"),
            (leaf + "\r\n\r\nProfile guidance", leaf, "Profile guidance"),
            (leaf + "\n\nProfile guidance", leaf, "Profile guidance"),
            (leaf + "\r\n\n" + read_only + "\n\r\nProfile guidance", f"{leaf}\n\n{read_only}", "Profile guidance"),
            (leaf + "\r\n\n", leaf, ""),
            (leaf + "\r", leaf, leaf + "\r"),
            (leaf + "\r\r\n\nProfile guidance", leaf, leaf + "\r\r\n\nProfile guidance"),
            (leaf + "\rProfile guidance", leaf, leaf + "\rProfile guidance"),
            (reporting + "\r\n\n" + leaf + "\n\r\nGuidance", f"{reporting}\n\n{leaf}", "Guidance"),
        ]
        script = (
            "import json, sys\n"
            "from paseo_flow import router\n"
            "text, static = json.loads(sys.argv[1])\n"
            "print(json.dumps(router.unmanaged_profile_prompt(text, static)))\n"
        )
        for text, static, expected in cases:
            with self.subTest(text=text[:48]):
                proc = subprocess.run(
                    [sys.executable, "-c", script, json.dumps([text, static])],
                    capture_output=True, text=True, timeout=2,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(json.loads(proc.stdout), expected)
        self.assertEqual(router.after_leading_rule(leaf + "\r\n\nBody", leaf), "Body")
        self.assertEqual(router.after_leading_rule(leaf + "\n\r\nBody", leaf), "Body")

    def test_structural_headlines_render_inert_previews_and_preserve_body(self):
        resident = router.ResidentPolicy(
            roles=frozenset({"implementer"}), scope_role="resident-implementer",
            profile_name="Implementer", normalize_task=lambda task: task,
            reject_non_resident_task=lambda task: None, find_candidate=None, lock_name=None,
            turn_prompt=lambda role: ("Resident instructions for this turn.", None),
        )
        grant = "Bounded two-level delegation authorized for this turn only."
        policy = replace(router.DEFAULT_POLICY, resident=resident, split_guard_fn=lambda *a, **k: (
            f"{router.LEAF}\n\n{router.READ_ONLY}", grant,
        ))
        args = cli.parser().parse_args(["dispatch", "implementer", "--workspace", "ws", "--task", "task"])
        for marker in (
            "```yaml", "~~~md", "> ```yaml", "- ```yaml", "1. ```yaml",
            "# Heading", "<!-- hidden", "<pre>", "---", "| a | b |",
            "<b>bold</b>",
            "TASK-42｜修正 <!-- hidden -->",
            "TASK-42｜修正 <script>alert(1)</script>",
            "TASK-42｜修正 <SCRIPT>",
            "TASK-42｜修正 <pre>code</pre>",
            "TASK-42｜修正 </div>",
            "TASK-42｜修正 <img src=x>",
            "TASK-42｜修正 <svg/onload=alert(1)>",
            'TASK-42｜修正 <a href="javascript:alert(1)">click</a>',
            'TASK-42｜修正 <b class="x">bold</b>',
            'TASK-42｜修正 <?xml version="1.0"?>',
            "TASK-42｜修正 <?php echo 1 ?>",
            "<?",
            "TASK-42｜修正 <!DOCTYPE html>",
            "TASK-42｜修正 <![CDATA[x]]>",
            "TASK-42｜修正 <blockquote>quote</blockquote>",
        ):
            with self.subTest(marker=marker):
                prompt = f"{marker}\nkey: value\n"
                brief = router.build_brief(args, False, prompt, None, True, policy=policy, static_at_launch=False)
                headline = brief.splitlines()[0]
                self.assertLessEqual(len(headline), router.HEADLINE_LIMIT)
                for forbidden in ("`", "~", "<", ">", "#", "|"):
                    self.assertNotIn(forbidden, headline)
                self.assertNotRegex(headline, r"^(?:[-+*]|\d+[.)])\s|^-{3,}$")
                self.assertTrue(brief.endswith(prompt))
                body_pos = brief.rfind(prompt)
                for control in (grant, router.LEAF, router.READ_ONLY, "Resident instructions for this turn."):
                    pos = brief.find(control)
                    self.assertGreater(pos, len(headline))
                    self.assertLess(pos, body_pos)

    def test_explicit_headlines_allow_ordinary_project_punctuation(self):
        for headline in (
            "C++｜修復編譯錯誤",
            "C#｜修正介面",
            "F#｜更新套件",
            "Next.js｜調整快取",
            "org/repo｜修正 CI",
            "@scope/pkg｜升級相依",
            "R&D｜評估方案",
            "App (iOS)｜修正閃退",
            "Eric's App｜更新設定",
            "TASK-42｜修正 a<b 判斷",
            "C++｜修正 vector<int> 轉換",
            "TASK-42｜修正 Map<string, int> 與 x<y",
            "C++｜修正 std::vector<std::pair<int, double>> 排序",
            "TASK-42｜修正 a<b && c=d>e",
            "Java｜修正 List<?> 型別推斷",
            "Java｜修正 List<? extends Number> 型別推斷",
            "TASK-42｜追蹤 A --> B",
        ):
            with self.subTest(headline=headline):
                body = "詳細內容\n- item\n  key: val\n"
                self.prompt.write_text(f"{headline}\n{body}", encoding="utf-8")
                self.route("reader", task=headline)
                sent = self.paseo.steps("send_agent_prompt")[-1]["prompt"]
                self.assertEqual(sent, f"{headline}\n\n{body}")
                self.assertEqual(sent.count(headline), 1)
        for frame in ("Frame: locked｜details\nbody\n", "```yaml｜foo\nbody\n", "1. Review｜details\nbody\n"):
            with self.subTest(frame=frame):
                self.prompt.write_text(frame, encoding="utf-8")
                self.route("reader", task=frame.splitlines()[0])
                sent = self.paseo.steps("send_agent_prompt")[-1]["prompt"]
                self.assertTrue(sent.endswith(frame))

    def test_launch_proof_is_bound_to_agent_and_static_guard_version(self):
        static = f"{router.LEAF}\n\n{router.READ_ONLY}"

        def split(role, review, *, workspace, task, caller, delegated, delegable):
            return static, f"Scope for this turn: {caller}."

        policy = replace(router.DEFAULT_POLICY, split_guard_fn=split)
        first = self.route("reader", policy=policy)
        self.assertEqual(self.paseo.steps("create_agent")[-1]["settings"]["systemPrompt"], static)
        sent = self.paseo.steps("send_agent_prompt")[-1]["prompt"]
        self.assertEqual(sent, f"Original private brief\n\nScope for this turn: {first['agent']}.")

        self.prompt.write_text("Second read", encoding="utf-8")
        second = self.route("reader", policy=policy)
        other = self.route("reader", task="another", policy=policy)
        self.assertEqual(second["agent"], first["agent"])
        self.assertNotIn(router.READ_ONLY, self.paseo.steps("send_agent_prompt")[-2]["prompt"])

        first_record = self.state["dispatchRecords"][first["agent"]]
        original_proof = first_record["launchRules"]
        first_record["launchRules"] = self.state["dispatchRecords"][other["agent"]]["launchRules"]
        self.prompt.write_text("Third read", encoding="utf-8")
        self.assertEqual(self.route("reader", policy=policy)["agent"], first["agent"])
        self.assertIn(static, self.paseo.steps("send_agent_prompt")[-1]["prompt"])

        first_record["launchRules"] = original_proof
        static += "\n\nKeep the source payload private."
        self.prompt.write_text("Fourth read", encoding="utf-8")
        self.assertEqual(self.route("reader", policy=policy)["agent"], first["agent"])
        self.assertIn(static, self.paseo.steps("send_agent_prompt")[-1]["prompt"])

    def test_unsplit_callback_stays_per_turn_and_is_not_called_to_compose_launch(self):
        calls = []

        def legacy_guard(role, review, *, workspace, task, caller, delegated, delegable):
            calls.append(caller)
            return f"Legacy turn restriction for {caller}."

        policy = replace(router.DEFAULT_POLICY, turn_guard_fn=legacy_guard)
        first = self.route("implementer", policy=policy)
        self.prompt.write_text("TASK-42｜Verify current assignment", encoding="utf-8")
        second = self.route("implementer", policy=policy)
        child = first["agent"]
        self.assertEqual(second["agent"], child)
        self.assertEqual(calls, [child, child])
        launch = self.paseo.steps("create_agent")[-1]["settings"]["systemPrompt"]
        self.assertIn(router.IMPLEMENTER_REPORTING_POLICY, launch)
        self.assertNotIn("Legacy turn restriction", launch)
        for send in self.paseo.steps("send_agent_prompt"):
            self.assertTrue(send["prompt"].endswith(f"Legacy turn restriction for {child}."))

    def test_resident_aliases_reuse_launch_proof_without_reusing_turn_permissions(self):
        roles = ("resident-reader", "resident-export", "resident-writer", "resident-audit")
        permissions = dict(zip(roles, ("Read records.", "Export the report.",
                                       "Update one record.", "Inspect the audit trail.")))
        static = router.LEAF
        profile = "Shared Resident"
        self.paseo.add(profile, "codex", "resident-model")

        def find_candidate(args, caller, agents, frame, scope, *, excluded):
            matches = [
                row for row in agents
                if row.get("parentAgentId") == caller and row["agentId"] not in excluded
                and row["labels"].get(router.SCOPE) == scope
                and row["labels"].get(router.PROFILE) == profile
            ]
            return matches[0] if len(matches) == 1 else None

        resident = router.ResidentPolicy(
            roles=frozenset(roles), scope_role="resident", profile_name=profile,
            normalize_task=lambda task: task, reject_non_resident_task=lambda task: None,
            find_candidate=find_candidate, lock_name=lambda *args: "resident.lock",
            turn_prompt=lambda role: (f"Role instructions for {role}.", None),
        )
        policy = replace(
            router.DEFAULT_POLICY, routes=dict.fromkeys(roles, (profile,)), resident=resident,
            split_guard_fn=lambda role, review, **context: (static, permissions[role]),
        )
        commands = cli.Parser().add_subparsers(dest="command", required=True)
        router.add_commands(commands, policy=policy)

        def dispatch(role, headline):
            self.prompt.write_text(headline, encoding="utf-8")
            args = commands.choices["dispatch"].parse_args(
                [role, "--session", self.caller, "--workspace", "ws",
                 "--task", "resident-task", "--prompt-file", str(self.prompt)]
            )
            args.command = "dispatch"
            result = router.Router(self.paseo, self.state, lambda: None, self.now, policy=policy).run(args)
            message = self.paseo.steps("send_agent_prompt")[-1]["prompt"]
            return result, message

        first, message = dispatch(roles[0], "Read the record\n\nInspect only the current revision.\n")
        self.assertEqual(message, f"Read the record\n\n{permissions[roles[0]]}\n\n"
                         f"Role instructions for {roles[0]}.\n\nInspect only the current revision.\n")
        child = first["agent"]
        saved_record = self.state["dispatchRecords"][child].copy()
        self.assertIn("launchRules", saved_record)
        for role in roles[1:]:
            with self.subTest(role=role):
                followup, message = dispatch(role, f"Work as {role}")
                self.assertEqual((followup["action"], followup["agent"]), ("reuse", child))
                self.assertEqual(message, f"Work as {role}\n\n{permissions[role]}\n\nRole instructions for {role}.")
                self.assertEqual(self.state["dispatchRecords"][child], saved_record)

        static = f"{router.LEAF}\n\nApply the updated fixed rule."
        _, message = dispatch(roles[2], "Verify the changed rule")
        self.assertIn(static, message)
        self.assertIn(permissions[roles[2]], message)
        self.assertEqual(self.state["dispatchRecords"][child], saved_record)

        static = router.LEAF
        labels = self.paseo.agents[child]["labels"]
        creation_attempt = labels[router.REQUEST]
        labels[router.REQUEST] = "different-creation-attempt"
        _, message = dispatch(roles[3], "Verify the changed creation identity")
        self.assertIn(router.LEAF, message)
        self.assertIn(permissions[roles[3]], message)

        labels[router.REQUEST] = creation_attempt
        self.state["dispatchRecords"][child]["launchRules"] = router.digest(
            "resident-launch-rules-v2", resident.scope_role, labels[router.SCOPE], "ws", self.caller,
            child, profile, creation_attempt, static,
        )
        _, message = dispatch(roles[1], "Verify a preexisting launch proof")
        self.assertIn(router.LEAF, message)
        self.assertIn(permissions[roles[1]], message)
        self.state["dispatchRecords"][child]["launchRules"] = saved_record["launchRules"]
        _, message = dispatch(roles[1], "Verify the current launch proof")
        self.assertEqual(message, f"Verify the current launch proof\n\n{permissions[roles[1]]}\n\n"
                         f"Role instructions for {roles[1]}.")
        self.assertEqual(len(self.paseo.steps("create_agent")), 1)

    def test_long_and_structured_headlines_keep_the_original_prompt(self):
        for title, expected in (
            ("修" * 200, "修" * 119 + "…"),
            ("    indented Markdown", "indented Markdown"),
            ("```yaml", "Structured brief: yaml"),
            ("Structured frame", "Structured frame"),
        ):
            with self.subTest(title=title):
                prompt = f"\n{title}\n  key: value\n\n"
                self.prompt.write_text(prompt, encoding="utf-8")
                self.route("reader")
                sent = self.paseo.steps("send_agent_prompt")[-1]["prompt"]
                headline = sent.splitlines()[0]
                self.assertLessEqual(len(headline), 120)
                self.assertEqual(headline, expected)
                self.assertTrue(sent.endswith(prompt))

    def test_warm_reuse_is_scoped_and_does_not_refresh_profiles(self):
        first = self.route("reader")
        self.prompt.write_text("Follow-up with a new question", encoding="utf-8")
        self.assertEqual(self.route("reader")["agent"], first["agent"])
        self.assertEqual(self.paseo.steps("send_agent_prompt")[1]["activeTurnBehavior"], "steer")
        self.assertEqual(len(self.paseo.steps("list_profiles")), 1)
        other_caller = "00000000-0000-4000-8000-000000000002"
        self.paseo.agents[other_caller] = dict(
            agentId=other_caller, workspaceId="ws", status="idle", labels={}, model="gemini-example-impl"
        )
        other_ws_caller = "00000000-0000-4000-8000-000000000003"
        self.paseo.agents[other_ws_caller] = dict(
            agentId=other_ws_caller,
            workspaceId="other",
            status="idle",
            labels={},
            model="gemini-example-impl",
        )
        for dimensions in (
            dict(session=other_caller),
            dict(session=other_ws_caller, workspace="other"),
            dict(task="other"),
        ):
            self.assertEqual(self.route("reader", **dimensions)["action"], "create")
        self.assertEqual(
            [s["agentId"] for s in self.paseo.steps("send_agent_prompt")].count(first["agent"]),
            2,
        )

    def test_modes_and_role_override(self):
        self.paseo.profiles["Reviewer"]["systemPrompt"] += f"\n\n{router.IMPLEMENTER_REPORTING_POLICY}"
        self.assertEqual(self.select("implementer")["mode"], "full-access")
        self.assertEqual(self.route("implementer")["mode"], "full-access")
        self.assertEqual(self.paseo.steps("create_agent")[0]["settings"]["modeId"], "full-access")

        self.assertEqual(self.review("--quota-failed", "Reviewer")["mode"], "bypass")
        self.assertEqual(self.paseo.steps("create_agent")[1]["settings"]["modeId"], "bypass")

        self.route("reader")
        self.assertNotIn("modeId", self.paseo.steps("create_agent")[2]["settings"])

        result = self.review("--frame", "branch:frame-override")
        launch = self.paseo.steps("create_agent")[3]
        sent = self.paseo.steps("send_agent_prompt")[3]
        self.assertEqual(result["mode"], "auto-review")
        self.assertEqual(
            launch["settings"],
            dict(
                modeId="auto-review",
                thinkingOptionId="high",
                features={"fast_mode": True},
                systemPrompt=f"{router.LEAF}\n\n{router.READ_ONLY}\n\ndefault\n\nExact role body",
            ),
        )
        self.assertNotIn("initialPrompt", launch)
        self.assertNotIn(router.READ_ONLY, sent["prompt"])
        self.assertRegex(launch["labels"][router.REQUEST], r"^[0-9a-f]{64}$")
        self.assertNotIn("Original private brief", json.dumps(self.state))

    def test_review_requires_frame_and_supports_custom_order_and_delta(self):
        args = cli.parser().parse_args(
            [
                "dispatch",
                "diff-review-agent",
                "--session",
                self.caller,
                "--workspace",
                "ws",
                "--task",
                "t",
                "--prompt-file",
                str(self.prompt),
            ]
        )
        with self.assertRaisesRegex(router.Blocked, "--frame"):
            router.Router(self.paseo, self.state, lambda: None, self.now).run(args)
        self.assertEqual(self.select("reviewer")["profile"], "Reviewer")
        self.assertEqual(self.review("--dry-run")["profile"], "Reviewer")

        first = self.review()
        delta = "---\nrevision: 1\n---\nChanged lines only\n"
        self.prompt.write_text(delta, encoding="utf-8")
        result = self.review("--delta", "1")
        self.assertEqual(result["agent"], first["agent"])
        sent = self.paseo.steps("send_agent_prompt")[-1]["prompt"]
        self.assertEqual(sent.splitlines()[0], "Structured brief")
        self.assertTrue(sent.endswith(delta))
        self.paseo.agents[first["agent"]]["status"] = "closed"
        with self.assertRaisesRegex(router.Blocked, "--full-prompt-file"):
            self.review("--delta", "2", "--quota-failed", "Reviewer")
        full_heading = "TASK-42｜Full review scope"
        full_frame = "Frame: branch:frame-1\n  Review from the original revision.\n"
        full = f"{full_heading}\n{full_frame}"
        self.full.write_text(full, encoding="utf-8")
        fresh = self.review(
            "--delta",
            "2",
            "--quota-failed",
            "Reviewer",
            "--full-prompt-file",
            str(self.full),
        )
        self.assertEqual(fresh["profile"], "Fallback Reviewer")
        self.assertNotIn("initialPrompt", self.paseo.steps("create_agent")[-1])
        sent = self.paseo.steps("send_agent_prompt")[-1]["prompt"]
        self.assertEqual(sent, f"{full_heading}\n\n{full_frame}")
        self.assertNotIn("Changed lines only", sent)

        self.assertEqual(self.review("--frame", "branch:frame-2")["action"], "create")

        (self.root / "routes.json").write_text(
            json.dumps({"diff-review-agent": ["Fallback Reviewer", "Reviewer"]}),
            encoding="utf-8",
        )
        self.assertEqual(self.review("--frame", "branch:frame-3")["profile"], "Fallback Reviewer")

    def test_ambiguous_send_and_duplicate_ack_and_confirmed_not_sent(self):
        first = self.route("reader")
        self.assertEqual(self.route("reader")["action"], "already-sent")
        self.assertEqual(len(self.paseo.steps("create_agent")), 1)

        self.prompt.write_text("Another brief", encoding="utf-8")
        self.paseo.timeout = "send_agent_prompt"
        for _ in range(2):
            with self.assertRaisesRegex(router.Blocked, "outcome uncertain"):
                self.route("reader")
        self.assertEqual(len(self.paseo.steps("send_agent_prompt")), 2)
        self.assertEqual(len(self.paseo.steps("create_agent")), 1)

        self.paseo.timeout = "create_agent"
        with self.assertRaisesRegex(router.Blocked, "outcome uncertain"):
            self.route("reader", task="t-create")
        original = self.paseo.steps("create_agent")[-1]
        self.prompt.write_text("Changed prompt", encoding="utf-8")
        with self.assertRaisesRegex(router.Blocked, "same pending attempt"):
            self.route("reader", "--confirmed-not-sent", task="t-create")
        self.prompt.write_text("Another brief", encoding="utf-8")
        self.paseo.agents["recovered"] = dict(
            agentId="recovered",
            workspaceId="ws",
            status="idle",
            labels=original["labels"],
            model="vendor/reader-a",
            parentAgentId=self.caller,
        )
        self.paseo.timeout = None
        result = self.route("reader", "--confirmed-not-sent", task="t-create")
        self.assertEqual((result["action"], result["agent"]), ("create", "recovered"))
        self.assertEqual(self.route("reader", task="t-create")["action"], "already-sent")
        self.assertEqual(first["agent"] != "recovered", True)

    def test_cli_one_json_with_stdin_and_clean_home_cache(self):
        cache = self.root / "cache"
        with patch("paseo_flow.paseo_transport.call", self.paseo), \
             patch.object(cli, "CACHE_DIR", cache), \
             patch("sys.stdin", io.StringIO("brief")), \
             contextlib.redirect_stdout(io.StringIO()) as out:
            code = cli.main(
                [
                    "dispatch",
                    "reader",
                    "--workspace",
                    "ws",
                    "--task",
                    "t",
                    "--session",
                    self.caller,
                    "--dry-run",
                ]
            )
        self.assertEqual(code, 0)
        self.assertTrue(json.loads(out.getvalue())["dry_run"])
        self.assertEqual(self.paseo.steps("create_agent"), [])
        self.assertEqual(cache.stat().st_mode & 0o777, 0o700)

    def test_uuid_session_env_precedence_and_post_create_guards(self):
        caller_uuid = "20000000-0000-4000-8000-000000000001"
        other_uuid = "30000000-0000-4000-8000-000000000002"
        for uid in (caller_uuid, other_uuid):
            self.paseo.agents[uid] = dict(
                agentId=uid, workspaceId="ws", status="idle", labels={}, model="gemini-example-impl"
            )
        with patch.dict(os.environ, {"PASEO_AGENT_ID": caller_uuid}):
            with self.assertRaisesRegex(router.Blocked, "conflicts"):
                self.select("reader", session=other_uuid)
            with self.assertRaisesRegex(router.Blocked, "conflicts"):
                self.route("reader", "--dry-run", session=other_uuid)
            res = self.route("reader", session="WORK_SESSION")
        self.assertEqual(res["action"], "create")
        self.assertEqual(self.paseo.steps("create_agent")[-1]["callerAgentId"], caller_uuid)

        for bad in ("WORK_SESSION", "s", "00000000", "   "):
            with self.assertRaises(router.Blocked):
                self.route("reader", session=bad)
            with self.assertRaises(router.Blocked):
                self.route("reader", "--dry-run", session=bad)
        self.assertEqual(self.select("reader", session="WORK_SESSION")["profile"], "Reader")

        self.paseo.create_override = lambda aid, args: {
            "agentId": aid,
            "parentAgentId": "90000000-0000-4000-8000-000000000099",
        }
        with self.assertRaises(router.Blocked):
            self.route("reader", session=caller_uuid, task="task-bad-parent")
        self.assertEqual(len(self.paseo.steps("send_agent_prompt")), 1)

    def test_phase1_pending_stages_and_sibling_redirect_and_recovery_recheck(self):
        self.paseo.timeout = "create_agent"
        with self.assertRaisesRegex(router.Blocked, "outcome uncertain"):
            self.route("reader", task="t-stage1")
        self.paseo.timeout = None
        pending = self.state["tasks"][router.digest("ws", "t-stage1")]["pending"]
        self.assertEqual(pending["stage"], "create")
        labels = self.paseo.steps("create_agent")[-1]["labels"]
        self.paseo.agents["empty-child"] = dict(
            agentId="empty-child",
            workspaceId="ws",
            status="closed",
            labels=labels,
            model="vendor/reader-a",
            parentAgentId=self.caller,
        )
        with self.assertRaises(router.Blocked):
            self.route("reader", "--confirmed-not-sent", task="t-stage1")
        self.paseo.agents["empty-child"]["status"] = "idle"
        recovered = self.route("reader", "--confirmed-not-sent", task="t-stage1")
        self.assertEqual((recovered["action"], recovered["agent"]), ("create", "empty-child"))
        self.assertEqual(self.route("reader", task="t-stage1")["action"], "already-sent")

        self.paseo.create_override = lambda aid, args: {"agentId": "empty-child"}
        with self.assertRaises(router.Blocked):
            self.route("reader", task="t-redirect")
        self.paseo.create_override = None

        self.paseo.timeout = "send_agent_prompt"
        with self.assertRaises(router.Blocked):
            self.review(task="t-rev-send")
        self.paseo.timeout = None
        agent = self.paseo.steps("send_agent_prompt")[-1]["agentId"]
        self.paseo.agents[agent]["parentAgentId"] = "90000000-0000-4000-8000-000000000099"
        with self.assertRaises(router.Blocked):
            self.review("--confirmed-not-sent", task="t-rev-send")

        self.paseo.agents[agent]["parentAgentId"] = self.caller
        resumed = self.review("--confirmed-not-sent", task="t-rev-send")
        self.assertEqual((resumed["action"], resumed["agent"]), ("create", agent))

    def test_dry_run_exposes_mcp_launch_fields_and_enables_warm_reuse(self):
        sel = self.select("reviewer")
        self.assertEqual(sel["thinkingOptionId"], "high")
        self.assertEqual(sel["features"], {"fast_mode": True})
        self.assertNotIn("labels", sel)

        preview = self.review("--dry-run")
        self.assertEqual(preview["action"], "create")
        self.assertEqual(preview["thinkingOptionId"], "high")
        self.assertEqual(preview["features"], {"fast_mode": True})
        self.assertEqual(preview["rolePromptPath"], str(self.role_file))
        self.assertEqual(preview["labels"][router.PROFILE], "Reviewer")
        self.assertIn(router.SCOPE, preview["labels"])
        self.assertEqual(self.state["tasks"], {})

        self.paseo.agents["manual-rev-1"] = dict(
            agentId="manual-rev-1",
            workspaceId="ws",
            status="idle",
            labels=preview["labels"],
            model="model-review-a",
            parentAgentId=self.caller,
        )
        with self.assertRaisesRegex(router.Blocked, "--delta"):
            self.review("--dry-run")
        delta_preview = self.review("--dry-run", "--delta", "1", "--full-prompt-file", str(self.full))
        self.assertEqual(
            delta_preview,
            {
                "action": "reuse",
                "profile": "Reviewer",
                "agent": "manual-rev-1",
                "dry_run": True,
                "turnGuard": router.turn_guard("diff-review-agent", True),
            },
        )

    def test_cancel_subscription_closed_child_allows_new_brief_without_daemon_writes(self):
        pending = self.route("reader", "--await-notify")
        self.assertEqual(pending["action"], "subscribe")
        child = pending["agent"]
        self.paseo.agents[child]["status"] = "closed"
        task_key = router.digest("ws", "task")
        persists = []

        def cancel(role="reader", *extra, session=None, workspace="ws", task="task", child_id=child):
            args = cli.parser().parse_args(
                [
                    "recover",
                    role,
                    "--session",
                    session or self.caller,
                    "--workspace",
                    workspace,
                    "--task",
                    task,
                    "--prompt-file",
                    str(self.prompt),
                    "--cancel-subscription",
                    child_id,
                    *extra,
                ]
            )
            return router.Router(self.paseo, self.state, lambda: persists.append(1), self.now).run(args)

        orig_call = self.paseo.__call__

        def guard_call(tool, **args):
            if tool in ("is_subscribed", "subscriptions", "list_profiles", "create_agent", "send_agent_prompt", "sync_model"):
                raise AssertionError(f"unexpected call during cancel: {tool}")
            if tool == "get_agent_status" and args.get("agentId") == child:
                raise AssertionError("cancel must not inspect closed child")
            return orig_call(tool, **args)

        with patch.object(self.paseo, "__call__", side_effect=guard_call):
            result = cancel()
        self.assertEqual(result, {"action": "cancelled", "agent": child, "sent": False})
        self.assertEqual(len(persists), 1)
        self.assertNotIn("pending", self.state["tasks"][task_key])
        self.assertNotIn(child, self.state.get("workers", ()))
        self.assertNotIn(child, self.state.get("dispatchRecords", {}))
        self.assertEqual(
            sum(len(f.get("completed", {})) for f in self.state["tasks"][task_key].get("frames", {}).values()),
            0,
        )

        with self.assertRaisesRegex(router.Blocked, "no verified unsent subscription"):
            self.route("reader", command="recover", session=self.caller)

        self.prompt.write_text("New replacement brief", encoding="utf-8")
        replacement = self.route("reader")
        self.assertEqual(replacement["action"], "create")
        self.assertNotEqual(replacement["agent"], child)
        self.assertEqual(len(self.paseo.steps("send_agent_prompt")), 1)
        self.assertEqual(self.paseo.steps("send_agent_prompt")[0]["agentId"], replacement["agent"])

    def test_cancel_subscription_rejects_mismatched_and_incompatible_options(self):
        pending = self.route("reader", "--await-notify")
        child = pending["agent"]
        task_key = router.digest("ws", "task")
        saved_pending = json.dumps(self.state["tasks"][task_key]["pending"], sort_keys=True)
        other_root = "20000000-0000-4000-8000-000000000002"
        self.paseo.agents[other_root] = dict(
            agentId=other_root, workspaceId="ws", status="idle", labels={}, model="gemini-example-impl"
        )
        other_ws_root = "20000000-0000-4000-8000-000000000003"
        self.paseo.agents[other_ws_root] = dict(
            agentId=other_ws_root, workspaceId="other-ws", status="idle", labels={}, model="gemini-example-impl"
        )
        persists = []

        def run_cancel(role="reader", *extra, session=None, workspace="ws", task="task", child_id=child, prompt=None):
            if prompt is not None:
                self.prompt.write_text(prompt, encoding="utf-8")
            else:
                self.prompt.write_text("Original private brief", encoding="utf-8")
            args = cli.parser().parse_args(
                [
                    "recover",
                    role,
                    "--session",
                    session or self.caller,
                    "--workspace",
                    workspace,
                    "--task",
                    task,
                    "--prompt-file",
                    str(self.prompt),
                    "--cancel-subscription",
                    child_id,
                    *extra,
                ]
            )
            return router.Router(self.paseo, self.state, lambda: persists.append(1), self.now).run(args)

        cases = [
            ("wrong-child", dict(child_id="other-child")),
            ("empty-child", dict(child_id="")),
            ("blank-child", dict(child_id="   ")),
            ("padded-child", dict(child_id=f" {child} ")),
            ("wrong-role", dict(role="Explore")),
            ("wrong-task", dict(task="other-task")),
            ("wrong-session", dict(session=other_root)),
            ("wrong-workspace", dict(session=other_ws_root, workspace="other-ws")),
            ("wrong-brief", dict(prompt="Different brief")),
            ("wrong-quota-failed", dict(extra=("--quota-failed", "Reader"))),
            ("with-await-notify", dict(extra=("--await-notify",))),
            ("with-refresh", dict(extra=("--refresh",))),
            ("with-dry-run", dict(extra=("--dry-run",))),
            ("with-prepare-notify", dict(extra=("--prepare-notify",))),
            ("with-confirmed-not-sent", dict(extra=("--confirmed-not-sent",))),
        ]
        for label, kw in cases:
            extra = kw.pop("extra", ())
            with self.subTest(case=label), self.assertRaises(router.Blocked):
                run_cancel(kw.pop("role", "reader"), *extra, **kw)
            self.assertEqual(
                json.dumps(self.state["tasks"][task_key]["pending"], sort_keys=True),
                saved_pending,
            )
            self.assertEqual(persists, [])

        # dispatch must not accept --cancel-subscription.
        with self.assertRaises(ValueError):
            cli.parser().parse_args(
                [
                    "dispatch",
                    "reader",
                    "--session",
                    self.caller,
                    "--workspace",
                    "ws",
                    "--task",
                    "task",
                    "--prompt-file",
                    str(self.prompt),
                    "--cancel-subscription",
                    child,
                ]
            )

        # Leaf caller cannot cancel.
        self.state.setdefault("workers", []).append(self.caller)
        with self.assertRaisesRegex(router.Blocked, "leaf cannot delegate"):
            run_cancel()
        self.state["workers"].remove(self.caller)
        if not self.state["workers"]:
            self.state.pop("workers")

        # Mismatched top-level pending["agent"] fails closed.
        self.state["tasks"][task_key]["pending"]["agent"] = "mismatch-id"
        with self.assertRaises(router.Blocked):
            run_cancel()
        self.state["tasks"][task_key]["pending"].pop("agent")

        self.assertEqual(persists, [])
        self.assertEqual(self.paseo.steps("send_agent_prompt"), [])

    def test_cancel_subscription_never_clears_create_send_legacy_or_unknown(self):
        self.paseo.timeout = "create_agent"
        with self.assertRaisesRegex(router.Blocked, "outcome uncertain"):
            self.route("reader", "--await-notify", task="t-uncertain")
        self.paseo.timeout = None
        task_key = router.digest("ws", "t-uncertain")
        persists = []

        def attempt_cancel(child_id):
            args = cli.parser().parse_args(
                [
                    "recover",
                    "reader",
                    "--session",
                    self.caller,
                    "--workspace",
                    "ws",
                    "--task",
                    "t-uncertain",
                    "--prompt-file",
                    str(self.prompt),
                    "--cancel-subscription",
                    child_id,
                ]
            )
            return router.Router(self.paseo, self.state, lambda: persists.append(1), self.now).run(args)

        pending = self.state["tasks"][task_key]["pending"]
        # stage="create" (even if an agent ID is attached).
        pending["agent"] = "agent-created"
        pending["choice"]["agent"] = "agent-created"
        with self.assertRaises(router.Blocked):
            attempt_cancel("agent-created")
        self.assertEqual(pending["stage"], "create")

        for bad_stage in ("send", None, "unknown"):
            with self.subTest(stage=bad_stage):
                if bad_stage is None:
                    pending.pop("stage", None)
                else:
                    pending["stage"] = bad_stage
                with self.assertRaises(router.Blocked):
                    attempt_cancel("agent-created")
                self.assertIn("pending", self.state["tasks"][task_key])
        self.assertEqual(persists, [])
        self.assertEqual(self.paseo.steps("send_agent_prompt"), [])

    def test_cancel_subscription_reviewer_frame_delta_and_no_impl_elevation(self):
        # Reviewer initial subscribe cancel requires exact frame.
        rev1 = self.review("--await-notify", task="t-rev")["agent"]
        with self.assertRaises(router.Blocked):
            self.route(
                "diff-review-agent",
                "--frame",
                "branch:other",
                "--cancel-subscription",
                rev1,
                command="recover",
                session=self.caller,
                task="t-rev",
            )
        cancelled = self.route(
            "diff-review-agent",
            "--frame",
            "branch:frame-1",
            "--cancel-subscription",
            rev1,
            command="recover",
            session=self.caller,
            task="t-rev",
        )
        self.assertEqual(cancelled, {"action": "cancelled", "agent": rev1, "sent": False})
        self.assertEqual(self.state.get("sessions", {}).get(router.digest(self.caller, self.caller), {}).get("profiles", {}).get("snapshot", {}).get("profiles") is not None, True)
        self.paseo.agents[rev1]["status"] = "closed"

        # Complete a review on a new frame, then cancel a warm delta subscribe while preserving receipts.
        rev2 = self.review("--frame", "branch:frame-2", task="t-rev")["agent"]
        self.assertNotEqual(rev2, rev1)
        self.prompt.write_text("Delta lines", encoding="utf-8")
        delta_wait = self.review(
            "--frame",
            "branch:frame-2",
            "--delta",
            "1",
            "--full-prompt-file",
            str(self.full),
            "--await-notify",
            task="t-rev",
        )
        self.assertEqual((delta_wait["action"], delta_wait["agent"]), ("subscribe", rev2))
        with self.assertRaises(router.Blocked):
            self.route(
                "diff-review-agent",
                "--frame",
                "branch:frame-2",
                "--delta",
                "2",
                "--full-prompt-file",
                str(self.full),
                "--cancel-subscription",
                rev2,
                command="recover",
                session=self.caller,
                task="t-rev",
            )
        with self.assertRaises(router.Blocked):
            self.route(
                "diff-review-agent",
                "--frame",
                "branch:frame-2",
                "--delta",
                "1",
                "--cancel-subscription",
                rev2,
                command="recover",
                session=self.caller,
                task="t-rev",
            )
        self.assertEqual(
            self.route(
                "diff-review-agent",
                "--frame",
                "branch:frame-2",
                "--delta",
                "1",
                "--full-prompt-file",
                str(self.full),
                "--cancel-subscription",
                rev2,
                command="recover",
                session=self.caller,
                task="t-rev",
            ),
            {"action": "cancelled", "agent": rev2, "sent": False},
        )
        self.assertIn(rev2, self.state["workers"])
        self.assertIn(rev2, self.state["dispatchRecords"])

        # Cancelling an unsent created implementer excludes it from reuse and grants no authority.
        self.prompt.write_text("Impl brief", encoding="utf-8")
        impl_uuid = "40000000-0000-4000-8000-000000000001"
        orig_override = self.paseo.create_override

        def uuid_impl(aid, args):
            row = self.paseo.agents.pop(aid)
            row["agentId"] = impl_uuid
            self.paseo.agents[impl_uuid] = row
            return {"agentId": impl_uuid}

        self.paseo.create_override = uuid_impl
        try:
            impl = self.route("implementer", "--await-notify", task="t-impl")["agent"]
        finally:
            self.paseo.create_override = orig_override
        self.assertEqual(impl, impl_uuid)
        first_impl_key = self.paseo.steps("create_agent")[-1]["labels"][router.REQUEST]
        self.assertEqual(
            self.route(
                "implementer",
                "--cancel-subscription",
                impl,
                command="recover",
                session=self.caller,
                task="t-impl",
            ),
            {"action": "cancelled", "agent": impl, "sent": False},
        )
        self.assertNotIn(impl, self.state.get("dispatchRecords", {}))
        self.assertNotIn(impl, self.state.get("workers", ()))
        self.prompt.write_text("Subsequent impl brief", encoding="utf-8")
        next_preview = self.route("implementer", "--dry-run", task="t-impl")
        self.assertEqual(next_preview["action"], "create")
        self.assertNotEqual(next_preview.get("agent"), impl)
        created_impl = self.route("implementer", task="t-impl")
        self.assertEqual(created_impl["action"], "create")
        self.assertNotEqual(created_impl["agent"], impl)
        self.assertNotEqual(
            self.paseo.steps("create_agent")[-1]["labels"][router.REQUEST],
            first_impl_key,
        )
        with self.assertRaisesRegex(router.Blocked, "leaf cannot delegate"):
            self.route(
                "reader",
                session=impl,
                task=f"{router.subtask_prefix('ws', 't-impl', impl)}r1",
            )

    def test_cancel_subscription_live_create_excludes_and_rotates_attempt(self):
        # Idempotency-key-honoring daemon wrapper: same key returns same child.
        by_key = {}
        orig_call = self.paseo.__call__

        def idempotent_paseo(tool, **args):
            if tool == "create_agent":
                key = args["labels"][router.REQUEST]
                if key in by_key:
                    return {"agentId": by_key[key]}
                res = orig_call(tool, **args)
                by_key[key] = res["agentId"]
                return res
            return orig_call(tool, **args)

        # Live reviewer initial retry on the same frame creates a fresh child with rotated key.
        with patch.object(self.paseo, "__call__", side_effect=idempotent_paseo):
            rev1 = self.review("--await-notify", task="t-live-rev")["agent"]
            key1 = self.paseo.steps("create_agent")[-1]["labels"][router.REQUEST]
            self.assertEqual(self.paseo.agents[rev1]["status"], "idle")
            cancelled = self.route(
                "diff-review-agent",
                "--frame",
                "branch:frame-1",
                "--cancel-subscription",
                rev1,
                command="recover",
                session=self.caller,
                task="t-live-rev",
            )
            self.assertEqual(cancelled, {"action": "cancelled", "agent": rev1, "sent": False})
            self.assertEqual(self.review("--dry-run", task="t-live-rev")["action"], "create")
            retried = self.review(task="t-live-rev")
            rev2 = retried["agent"]
            key2 = self.paseo.steps("create_agent")[-1]["labels"][router.REQUEST]
            self.assertEqual(retried["action"], "create")
            self.assertNotEqual(rev2, rev1)
            self.assertNotEqual(key2, key1)
            self.assertEqual(self.review(task="t-live-rev")["action"], "already-sent")
            self.assertEqual(self.review(task="t-live-rev")["agent"], rev2)
            self.assertNotIn(rev1, [s["agentId"] for s in self.paseo.steps("send_agent_prompt")])

        # Live reviewer delta after cancelled initial create requires full prompt and creates fresh child.
        with patch.object(self.paseo, "__call__", side_effect=idempotent_paseo):
            d1 = self.review("--await-notify", task="t-live-delta")["agent"]
            self.assertEqual(
                self.route(
                    "diff-review-agent",
                    "--frame",
                    "branch:frame-1",
                    "--cancel-subscription",
                    d1,
                    command="recover",
                    session=self.caller,
                    task="t-live-delta",
                ),
                {"action": "cancelled", "agent": d1, "sent": False},
            )
            self.prompt.write_text("Changed lines only", encoding="utf-8")
            with self.assertRaisesRegex(router.Blocked, "--full-prompt-file"):
                self.review("--delta", "1", task="t-live-delta")
            fresh = self.review(
                "--delta", "1", "--full-prompt-file", str(self.full), task="t-live-delta"
            )
            self.assertEqual(fresh["action"], "create")
            self.assertNotEqual(fresh["agent"], d1)
            sent_prompt = self.paseo.steps("send_agent_prompt")[-1]["prompt"]
            self.assertIn("Full review scope", sent_prompt)
            self.assertNotIn("Changed lines only", sent_prompt)

        # Cancelled live reader create rotates key; cancelled later reuse preserves normal warm reuse.
        self.prompt.write_text("Original private brief", encoding="utf-8")
        with patch.object(self.paseo, "__call__", side_effect=idempotent_paseo):
            r1 = self.route("reader", "--await-notify", task="t-live-helper")["agent"]
            r1_key = self.paseo.steps("create_agent")[-1]["labels"][router.REQUEST]
            self.route(
                "reader",
                "--cancel-subscription",
                r1,
                command="recover",
                session=self.caller,
                task="t-live-helper",
            )
            r2 = self.route("reader", task="t-live-helper")["agent"]
            r2_key = self.paseo.steps("create_agent")[-1]["labels"][router.REQUEST]
            self.assertNotEqual(r2, r1)
            self.assertNotEqual(r2_key, r1_key)
            self.prompt.write_text("Warm follow-up awaiting notify", encoding="utf-8")
            sub = self.route("reader", "--await-notify", task="t-live-helper")
            self.assertEqual((sub["action"], sub["agent"]), ("subscribe", r2))
            self.route(
                "reader",
                "--cancel-subscription",
                r2,
                command="recover",
                session=self.caller,
                task="t-live-helper",
            )
            self.prompt.write_text("Warm follow-up after cancelled reuse", encoding="utf-8")
            reused = self.route("reader", task="t-live-helper")
            self.assertEqual((reused["action"], reused["agent"]), ("reuse", r2))
            self.assertIn(r2, self.state["workers"])
            self.assertIn(r2, self.state["dispatchRecords"])
            self.assertNotIn(r1, self.state["workers"])

        # Buggy daemon returning an excluded cancelled child ID fails closed with zero sends.
        self.prompt.write_text("Original private brief", encoding="utf-8")
        b1 = self.route("reader", "--await-notify", task="t-buggy-daemon")["agent"]
        self.route(
            "reader",
            "--cancel-subscription",
            b1,
            command="recover",
            session=self.caller,
            task="t-buggy-daemon",
        )
        sends_before = len(self.paseo.steps("send_agent_prompt"))
        self.paseo.create_override = lambda aid, args: {"agentId": b1}
        try:
            with self.assertRaisesRegex(router.Blocked, "cancelled child"):
                self.route("reader", task="t-buggy-daemon")
        finally:
            self.paseo.create_override = None
        self.assertEqual(len(self.paseo.steps("send_agent_prompt")), sends_before)


class CrossPaseo(Paseo):
    def __init__(self):
        super().__init__()
        self.workspaces = []
        self.extra_agents = []
        self.workspace_has_more = False
        self.subscribed = False

    def __call__(self, tool, **args):
        if tool == "list_workspaces":
            self.calls.append((tool, args))
            out = {"workspaces": list(self.workspaces)}
            if self.workspace_has_more:
                out["hasMore"] = True
            return out
        if tool == "list_agents":
            self.calls.append((tool, args))
            return {"agents": [*self.agents.values(), *self.extra_agents]}
        if tool == "get_agent_status":
            self.calls.append((tool, args))
            if args["agentId"] in self.status_overrides:
                return self.status_overrides[args["agentId"]]
            agent = self.agents[args["agentId"]]
            snap = dict(
                id=agent["agentId"],
                model=agent.get("model"),
                parentAgentId=agent.get("parentAgentId"),
                workspaceId=agent.get("workspaceId"),
                archived=bool(agent.get("archivedAt")),
            )
            if "provider" in agent:
                snap["provider"] = agent["provider"]
            res = dict(status=agent["status"], snapshot=snap)
            if self.hook is not None:
                self.hook(tool, args, res)
            return res
        if tool == "create_agent":
            self.calls.append((tool, args))
            if self.timeout == tool:
                raise RuntimeError("private upstream output")
            provider, model = args["provider"].split("/", 1)
            agent_id = f"agent-{len(self.agents) + 1}"
            self.agents[agent_id] = dict(
                agentId=agent_id,
                workspaceId=args["workspaceId"],
                status="idle",
                labels=args["labels"],
                provider=provider,
                model=model,
                parentAgentId=args.get("callerAgentId"),
            )
            if self.create_override is not None:
                return self.create_override(agent_id, args)
            return {
                "agentId": agent_id,
                "workspaceId": args["workspaceId"],
                "parentAgentId": args.get("callerAgentId"),
            }
        return super().__call__(tool, **args)


class CrossWorkspaceReviewerTests(unittest.TestCase):
    def setUp(self):
        RoutingTests.setUp(self)
        self.paseo = CrossPaseo()
        self.paseo.add("Reader", "pi", "vendor/reader-a")
        self.paseo.add("Advisor", "codex", "model-review-a")
        self.paseo.add("Implementer", "antigravity", "gemini-example-impl", modeId="full-access")
        self.paseo.add(
            "Reviewer",
            "codex",
            "model-review-a",
            modeId="auto-review",
            thinkingOptionId="high",
            options={"fast_mode": True},
            systemPrompt="default",
        )
        self.paseo.add("Fallback Reviewer", "alt-provider", "model-review-b", modeId="bypass")
        for role in ("advisor", "plan-check-agent", "implementation-agent"):
            (self.root / f"{role}.md").write_text(
                f"---\nmodel: ignored\n---\nBody for {role}\n", encoding="utf-8"
            )
        self.parent = "10000000-0000-4000-8000-000000000001"
        self.other_parent = "10000000-0000-4000-8000-000000000002"
        self.paseo.agents[self.parent] = dict(
            agentId=self.parent, workspaceId="parent-ws", status="idle", labels={}, model="gemini-example-impl"
        )
        self.paseo.agents[self.other_parent] = dict(
            agentId=self.other_parent,
            workspaceId="parent-b",
            status="idle",
            labels={},
            model="gemini-example-impl",
        )
        self.paseo.workspaces = [
            dict(workspaceId="parent-ws", cwd="/parent", background=False),
            dict(workspaceId="parent-b", cwd="/parent-b", background=False),
            dict(workspaceId="target-a", cwd="/target-a", background=False),
            dict(workspaceId="target-b", cwd="/target-b", background=False),
        ]

    def run_cmd(
        self,
        command,
        role="diff-review-agent",
        *extra,
        session=None,
        workspace="target-a",
        task="TASK-1",
        frame="pr-1:f1",
        prompt_file=None,
    ):
        if role.startswith("-"):
            extra = (role, *extra)
            role = "diff-review-agent"
        argv = [command, role, "--workspace", workspace, "--task", task]
        if session is not None:
            argv += ["--session", session]
        if command != "select-profile":
            if role in router.REVIEWS and frame is not None:
                argv += ["--frame", frame]
            argv += ["--prompt-file", str(prompt_file or self.prompt)]
        args = cli.parser().parse_args([*argv, *extra])
        return router.Router(self.paseo, self.state, lambda: None, self.now).run(args)

    def test_cross_workspace_dispatch_and_delta_reuse_for_both_reviewer_roles(self):
        for role, ws, env_mode in (("diff-review-agent", "target-a", True), ("reviewer", "target-b", False)):
            with self.subTest(role=role, env_mode=env_mode):
                env = {"PASEO_AGENT_ID": self.parent} if env_mode else {}
                session = "alias" if env_mode else self.parent
                with patch.dict(os.environ, env, clear=True):
                    preview = self.run_cmd("dispatch", role, "--dry-run", session=session, workspace=ws)
                    self.assertEqual(preview["action"], "create")
                    self.assertEqual(preview["profile"], "Reviewer")
                    self.assertIn(router.READ_ONLY, preview["turnGuard"])
                    created = self.run_cmd("dispatch", role, session=session, workspace=ws)
                    self.assertEqual(created["action"], "create")
                    create_call = self.paseo.steps("create_agent")[-1]
                    self.assertEqual(create_call["workspaceId"], ws)
                    self.assertEqual(create_call["callerAgentId"], self.parent)
                    self.assertNotIn("initialPrompt", create_call)
                    send_call = self.paseo.steps("send_agent_prompt")[-1]
                    self.assertEqual(send_call["agentId"], created["agent"])
                    self.assertIn(router.READ_ONLY, create_call["settings"]["systemPrompt"])
                    self.assertNotIn(router.READ_ONLY, send_call["prompt"])
                    self.assertEqual(self.paseo.agents[created["agent"]]["workspaceId"], ws)
                    self.assertEqual(self.paseo.agents[created["agent"]]["parentAgentId"], self.parent)

                    profiles_before = len(self.paseo.steps("list_profiles"))
                    self.prompt.write_text(f"Delta round for {role}", encoding="utf-8")
                    reused = self.run_cmd(
                        "dispatch",
                        role,
                        "--delta",
                        "1",
                        "--full-prompt-file",
                        str(self.full),
                        session=session,
                        workspace=ws,
                    )
                    self.assertEqual((reused["action"], reused["agent"]), ("reuse", created["agent"]))
                    self.assertEqual(len(self.paseo.steps("list_profiles")), profiles_before)
                    self.prompt.write_text("Original private brief", encoding="utf-8")

    def test_cross_workspace_warm_reuse_handles_ls_combined_provider_format(self):
        with patch.dict(os.environ, {}, clear=True):
            created = self.run_cmd("dispatch", session=self.parent, workspace="target-a")
            child = created["agent"]
            orig_call = self.paseo.__call__

            def real_shape(tool, **args):
                res = orig_call(tool, **args)
                if tool == "list_agents":
                    return {
                        "agents": [
                            {**a, "provider": f'{a["provider"]}/{a["model"]}'}
                            if a["agentId"] == child
                            else a
                            for a in res["agents"]
                        ]
                    }
                return res

            self.prompt.write_text("Delta with real ls provider/model shape", encoding="utf-8")
            reused = router.Router(real_shape, self.state, lambda: None, self.now).run(
                cli.parser().parse_args(
                    [
                        "dispatch",
                        "diff-review-agent",
                        "--session",
                        self.parent,
                        "--workspace",
                        "target-a",
                        "--task",
                        "TASK-1",
                        "--frame",
                        "pr-1:f1",
                        "--delta",
                        "1",
                        "--full-prompt-file",
                        str(self.full),
                        "--prompt-file",
                        str(self.prompt),
                    ]
                )
            )
            self.assertEqual((reused["action"], reused["agent"]), ("reuse", child))
            pending = self.state["tasks"][router.digest("target-a", "TASK-1")]
            self.assertNotIn("pending", pending)

    def test_cross_workspace_isolates_targets_parents_and_ignores_foreign_scope_matches(self):
        with patch.dict(os.environ, {}, clear=True):
            a = self.run_cmd("dispatch", session=self.parent, workspace="target-a")
            b = self.run_cmd("dispatch", session=self.parent, workspace="target-b")
            local = self.run_cmd("dispatch", session=self.parent, workspace="parent-ws")
            other = self.run_cmd("dispatch", session=self.other_parent, workspace="target-a")
            self.assertEqual(len({a["agent"], b["agent"], local["agent"], other["agent"]}), 4)

            self.paseo.agents["foreign-copy"] = dict(
                self.paseo.agents[a["agent"]], agentId="foreign-copy", workspaceId="parent-ws"
            )
            self.paseo.agents["other-copy"] = dict(
                self.paseo.agents[a["agent"]], agentId="other-copy", workspaceId="target-b"
            )
            self.prompt.write_text("Delta on target-a", encoding="utf-8")
            reused = self.run_cmd(
                "dispatch",
                "diff-review-agent",
                "--delta",
                "1",
                "--full-prompt-file",
                str(self.full),
                session=self.parent,
                workspace="target-a",
            )
            self.assertEqual((reused["action"], reused["agent"]), ("reuse", a["agent"]))

    def test_cross_workspace_rejects_wrong_child_ownership_and_workspace(self):
        with patch.dict(os.environ, {}, clear=True):
            created = self.run_cmd("dispatch", session=self.parent, workspace="target-a")
            child = created["agent"]
            self.paseo.agents[child]["parentAgentId"] = self.other_parent
            self.prompt.write_text("Should not reuse wrong parent", encoding="utf-8")
            with self.assertRaisesRegex(router.Blocked, "fresh review requires"):
                self.run_cmd(
                    "dispatch", "diff-review-agent", "--delta", "1", session=self.parent, workspace="target-a"
                )
            self.paseo.agents[child]["parentAgentId"] = None
            with self.assertRaisesRegex(router.Blocked, "fresh review requires"):
                self.run_cmd(
                    "dispatch", "diff-review-agent", "--delta", "1", session=self.parent, workspace="target-a"
                )
            self.paseo.agents[child]["parentAgentId"] = self.parent

            self.paseo.create_override = lambda aid, args: {
                "agentId": aid,
                "workspaceId": "target-b",
                "parentAgentId": self.parent,
            }
            with self.assertRaisesRegex(router.Blocked, "outcome uncertain"):
                self.run_cmd("dispatch", session=self.parent, workspace="target-a", task="TASK-2")
            self.paseo.create_override = lambda aid, args: {
                "agentId": aid,
                "workspaceId": "target-a",
                "parentAgentId": self.other_parent,
            }
            with self.assertRaisesRegex(router.Blocked, "parent mismatch"):
                self.run_cmd("dispatch", session=self.parent, workspace="target-a", task="TASK-3")
            self.paseo.create_override = None

            next_id = f"agent-{len(self.paseo.agents) + 1}"
            self.paseo.status_overrides[next_id] = dict(
                status="idle",
                snapshot=dict(
                    id=next_id,
                    provider="codex",
                    model="model-review-a",
                    parentAgentId=self.parent,
                    workspaceId="parent-ws",
                    archived=False,
                ),
            )
            sends_before = len(self.paseo.steps("send_agent_prompt"))
            with self.assertRaisesRegex(router.Blocked, "workspace mismatch"):
                self.run_cmd("dispatch", session=self.parent, workspace="target-a", task="TASK-4")
            self.assertEqual(len(self.paseo.steps("send_agent_prompt")), sends_before)

    def test_cross_workspace_rejects_invalid_targets_and_parent_states(self):
        bad_targets = [
            ("missing", [dict(workspaceId="parent-ws", cwd="/parent")]),
            (
                "duplicate",
                [
                    dict(workspaceId="parent-ws", cwd="/parent"),
                    dict(workspaceId="target-a", cwd="/a1"),
                    dict(workspaceId="target-a", cwd="/a2"),
                ],
            ),
            (
                "archived",
                [
                    dict(workspaceId="parent-ws", cwd="/parent"),
                    dict(workspaceId="target-a", cwd="/target-a", archivedAt=1),
                ],
            ),
            (
                "background",
                [
                    dict(workspaceId="parent-ws", cwd="/parent"),
                    dict(workspaceId="target-a", cwd="/target-a", background=True),
                ],
            ),
            (
                "empty-cwd",
                [
                    dict(workspaceId="parent-ws", cwd="/parent"),
                    dict(workspaceId="target-a", cwd="   "),
                ],
            ),
            ("missing-parent-ws", [dict(workspaceId="target-a", cwd="/target-a")]),
            (
                "archived-parent-ws",
                [
                    dict(workspaceId="parent-ws", cwd="/parent", archived=True),
                    dict(workspaceId="target-a", cwd="/target-a"),
                ],
            ),
            (
                "dup-parent-ws",
                [
                    dict(workspaceId="parent-ws", cwd="/p1"),
                    dict(workspaceId="parent-ws", cwd="/p2"),
                    dict(workspaceId="target-a", cwd="/target-a"),
                ],
            ),
            (
                "empty-parent-cwd",
                [
                    dict(workspaceId="parent-ws", cwd="   "),
                    dict(workspaceId="target-a", cwd="/target-a"),
                ],
            ),
        ]
        for label, workspaces in bad_targets:
            with self.subTest(target=label), patch.dict(os.environ, {}, clear=True):
                self.paseo.workspaces = workspaces
                with self.assertRaises(router.Blocked):
                    self.run_cmd("dispatch", "--dry-run", session=self.parent, workspace="target-a")
        self.paseo.workspaces = [
            dict(workspaceId="parent-ws", cwd="/parent", background=True),
            dict(workspaceId="target-a", cwd="/target-a", background=False),
        ]
        with patch.dict(os.environ, {}, clear=True):
            bg_parent = self.run_cmd("dispatch", "--dry-run", session=self.parent, workspace="target-a")
            self.assertEqual(bg_parent["action"], "create")
        self.assertTrue(self.paseo.steps("list_workspaces")[-1]["includeBackground"])
        self.paseo.workspaces[0]["background"] = False
        self.paseo.workspace_has_more = True
        with patch.dict(os.environ, {}, clear=True), self.assertRaisesRegex(router.Blocked, "incomplete"):
            self.run_cmd("dispatch", "--dry-run", session=self.parent, workspace="target-a")
        self.paseo.workspace_has_more = False

        missing = "99999999-9999-4999-8999-999999999999"
        with patch.dict(os.environ, {}, clear=True), self.assertRaises(router.Blocked):
            self.run_cmd("dispatch", session=missing, workspace="target-a")
        with patch.dict(os.environ, {"PASEO_AGENT_ID": self.parent}, clear=True), \
             self.assertRaisesRegex(router.Blocked, "conflicts"):
            self.run_cmd("dispatch", session=self.other_parent, workspace="target-a")
        with patch.dict(os.environ, {}, clear=True), self.assertRaises(router.Blocked):
            self.run_cmd("dispatch", session="non-uuid", workspace="target-a")

        self.paseo.extra_agents = [dict(self.paseo.agents[self.parent], workspaceId="target-a")]
        with patch.dict(os.environ, {}, clear=True), self.assertRaisesRegex(router.Blocked, "ambiguous"):
            self.run_cmd("dispatch", session=self.parent, workspace="target-a")
        self.paseo.extra_agents = []

        orig = self.paseo.agents[self.parent].copy()
        for label, change in (
            ("empty-ws", {"workspaceId": " "}),
            ("archived", {"archivedAt": "2026-01-01T00:00:00Z"}),
            ("closed", {"status": "closed"}),
            ("labeled-leaf", {"labels": {router.SCOPE: "child-scope"}}),
        ):
            with self.subTest(parent=label), patch.dict(os.environ, {}, clear=True):
                self.paseo.agents[self.parent] = {**orig, **change}
                with self.assertRaises(router.Blocked):
                    self.run_cmd("dispatch", session=self.parent, workspace="target-a")
        self.paseo.agents[self.parent] = orig

        self.paseo.status_overrides[self.parent] = dict(
            status="idle",
            snapshot=dict(
                id=self.parent, model="gemini-example-impl", workspaceId="target-a", archived=False
            ),
        )
        with patch.dict(os.environ, {}, clear=True), self.assertRaisesRegex(
            router.Blocked, "workspace mismatch"
        ):
            self.run_cmd("dispatch", session=self.parent, workspace="target-a")
        del self.paseo.status_overrides[self.parent]

        self.state["workers"] = [self.parent]
        with patch.dict(os.environ, {}, clear=True), self.assertRaisesRegex(
            router.Blocked, "leaf cannot delegate"
        ):
            self.run_cmd("dispatch", session=self.parent, workspace="target-a")
        self.assertEqual(self.paseo.steps("create_agent"), [])
        self.assertEqual(self.paseo.steps("send_agent_prompt"), [])

    def test_non_reviewers_and_workspace_ops_cannot_cross_workspaces(self):
        with patch.dict(os.environ, {}, clear=True):
            for role in sorted(
                set(router.DEFAULT_ROUTES) - set(router.REVIEWER_ROLES) - router.IMPLEMENTER_ROLES
            ):
                with self.subTest(role=role):
                    with self.assertRaisesRegex(router.Blocked, "unavailable in requested workspace"):
                        self.run_cmd(
                            "dispatch", role, "--dry-run", session=self.parent, workspace="target-a", task="TASK-1"
                        )
                    with self.assertRaisesRegex(router.Blocked, "unavailable in requested workspace"):
                        self.run_cmd(
                            "recover", role, session=self.parent, workspace="target-a", task="TASK-1"
                        )
            with self.assertRaisesRegex(router.Blocked, "unavailable in requested workspace"):
                self.run_cmd("select-profile", "reviewer", session=self.parent, workspace="target-a")
            for argv in (
                ["doctor", "--session", self.parent, "--workspace", "target-a"],
                ["attach", self.other_parent, "--session", self.parent, "--workspace", "target-a"],
            ):
                with self.subTest(op=argv[0]), self.assertRaisesRegex(
                    router.Blocked, "unavailable in requested workspace"
                ):
                    router.Router(self.paseo, self.state, lambda: None, self.now).run(
                        cli.parser().parse_args(argv)
                    )
        self.assertEqual(self.paseo.steps("create_agent"), [])

    def test_cross_workspace_subscription_and_recovery_revalidate_everything(self):
        with patch.dict(os.environ, {}, clear=True):
            pending = self.run_cmd(
                "dispatch", "diff-review-agent", "--await-notify", session=self.parent, workspace="target-a"
            )
            self.assertEqual(pending["action"], "subscribe")
            child = pending["agent"]
            self.paseo.subscribed = True

            with self.assertRaises(router.Blocked):
                self.run_cmd("recover", session=self.other_parent, workspace="target-a")
            with self.assertRaises(router.Blocked):
                self.run_cmd("recover", session=self.parent, workspace="target-b")
            with self.assertRaises(router.Blocked):
                self.run_cmd("recover", session=self.parent, workspace="target-a", frame="other")

            self.paseo.agents[self.parent]["status"] = "closed"
            with self.assertRaises(router.Blocked):
                self.run_cmd("recover", session=self.parent, workspace="target-a")
            self.paseo.agents[self.parent]["status"] = "idle"

            self.paseo.workspaces = [
                dict(workspaceId="parent-ws", cwd="/parent", background=False),
                dict(workspaceId="target-a", cwd="/target-a", background=True),
            ]
            with self.assertRaisesRegex(router.Blocked, "target workspace unavailable"):
                self.run_cmd("recover", session=self.parent, workspace="target-a")
            self.paseo.workspaces[1]["background"] = False

            self.paseo.agents[child]["workspaceId"] = "target-b"
            with self.assertRaises(router.Blocked):
                self.run_cmd("recover", session=self.parent, workspace="target-a")
            self.paseo.agents[child]["workspaceId"] = "target-a"

            self.paseo.agents[child]["model"] = "wrong-model"
            with self.assertRaisesRegex(router.Blocked, "model mismatch"):
                self.run_cmd("recover", session=self.parent, workspace="target-a")
            self.paseo.agents[child]["model"] = "model-review-a"

            self.paseo.agents[child]["provider"] = "other-provider"
            with self.assertRaisesRegex(router.Blocked, "provider mismatch"):
                self.run_cmd("recover", session=self.parent, workspace="target-a")
            self.paseo.agents[child]["provider"] = "codex"

            routes_path = self.root / "routes.json"
            routes_path.write_text('{"diff-review-agent":["Fallback Reviewer"]}', encoding="utf-8")
            with self.assertRaisesRegex(router.Blocked, "no longer eligible"):
                self.run_cmd("recover", session=self.parent, workspace="target-a")
            routes_path.unlink()

            self.assertEqual(self.paseo.steps("send_agent_prompt"), [])
            sent = self.run_cmd("recover", session=self.parent, workspace="target-a")
            self.assertEqual((sent["action"], sent["agent"]), ("create", child))
            self.assertEqual(len(self.paseo.steps("send_agent_prompt")), 1)

            self.paseo.subscribed = False
            self.prompt.write_text("Delta round awaiting notify", encoding="utf-8")
            sub = self.run_cmd(
                "dispatch",
                "diff-review-agent",
                "--await-notify",
                "--delta",
                "1",
                "--full-prompt-file",
                str(self.full),
                session=self.parent,
                workspace="target-a",
            )
            self.assertEqual((sub["action"], sub["agent"]), ("subscribe", child))
            self.paseo.subscribed = True
            self.paseo.agents[child]["model"] = "drifted"
            with self.assertRaisesRegex(router.Blocked, "model mismatch"):
                self.run_cmd(
                    "recover",
                    "diff-review-agent",
                    "--delta",
                    "1",
                    "--full-prompt-file",
                    str(self.full),
                    session=self.parent,
                    workspace="target-a",
                )
            self.paseo.agents[child]["model"] = "model-review-a"
            resumed = self.run_cmd(
                "recover",
                "diff-review-agent",
                "--delta",
                "1",
                "--full-prompt-file",
                str(self.full),
                session=self.parent,
                workspace="target-a",
            )
            self.assertEqual((resumed["action"], resumed["agent"]), ("reuse", child))
            self.assertEqual(len(self.paseo.steps("send_agent_prompt")), 2)

    def test_cross_workspace_create_recovery_confirmed_not_sent_and_note_profile_cache_miss(self):
        self.paseo.add(
            "UI Reviewer", "codex", "model-review-a", notes="paseo-flow: role=reviewer priority=1"
        )
        with patch.dict(os.environ, {}, clear=True):
            pending = self.run_cmd(
                "dispatch",
                "diff-review-agent",
                "--await-notify",
                session=self.parent,
                workspace="target-a",
                task="TASK-NOTE",
            )
            self.assertEqual(pending["profile"], "UI Reviewer")
            for sess in self.state["sessions"].values():
                sess.pop("profiles", None)
            self.paseo.subscribed = True
            sent = self.run_cmd(
                "recover", "diff-review-agent", session=self.parent, workspace="target-a", task="TASK-NOTE"
            )
            self.assertEqual((sent["action"], sent["profile"]), ("create", "UI Reviewer"))

            self.paseo.timeout = "create_agent"
            with self.assertRaisesRegex(router.Blocked, "outcome uncertain"):
                self.run_cmd(
                    "dispatch",
                    "diff-review-agent",
                    "--await-notify",
                    session=self.parent,
                    workspace="target-a",
                    task="TASK-CREATE",
                )
            self.paseo.timeout = None
            labels = self.paseo.steps("create_agent")[-1]["labels"]
            self.paseo.agents["foreign-empty"] = dict(
                agentId="foreign-empty",
                workspaceId="parent-ws",
                parentAgentId=self.parent,
                labels=labels,
                provider="codex",
                model="model-review-a",
                status="idle",
                waitingOn=0,
                lastUserMessageAt=None,
            )
            with self.assertRaisesRegex(router.Blocked, "one existing empty child"):
                self.run_cmd(
                    "recover", "diff-review-agent", session=self.parent, workspace="target-a", task="TASK-CREATE"
                )
            self.paseo.agents["target-empty"] = dict(
                self.paseo.agents["foreign-empty"], agentId="target-empty", workspaceId="target-a"
            )
            recovered = self.run_cmd(
                "recover", "diff-review-agent", session=self.parent, workspace="target-a", task="TASK-CREATE"
            )
            self.assertEqual((recovered["action"], recovered["agent"]), ("create", "target-empty"))

            self.paseo.timeout = "send_agent_prompt"
            with self.assertRaisesRegex(router.Blocked, "outcome uncertain"):
                self.run_cmd(
                    "dispatch", "diff-review-agent", session=self.parent, workspace="target-a", task="TASK-SEND"
                )
            self.paseo.timeout = None
            send_child = self.paseo.steps("send_agent_prompt")[-1]["agentId"]
            self.paseo.agents[send_child]["model"] = "mutated"
            with self.assertRaisesRegex(router.Blocked, "model mismatch"):
                self.run_cmd(
                    "dispatch",
                    "diff-review-agent",
                    "--confirmed-not-sent",
                    session=self.parent,
                    workspace="target-a",
                    task="TASK-SEND",
                )
            self.paseo.agents[send_child]["model"] = "model-review-a"
            retried = self.run_cmd(
                "dispatch",
                "diff-review-agent",
                "--confirmed-not-sent",
                session=self.parent,
                workspace="target-a",
                task="TASK-SEND",
            )
            self.assertEqual((retried["action"], retried["agent"]), ("create", send_child))

    def test_cross_workspace_revalidates_caller_leaf_change_before_delivery(self):
        with patch.dict(os.environ, {}, clear=True):
            created = self.run_cmd("dispatch", session=self.parent, workspace="target-a")
            child = created["agent"]
            seen = []

            def turn_parent_into_leaf(tool, args, res):
                if tool == "get_agent_status" and args["agentId"] == child:
                    seen.append(1)
                    if len(seen) == 1:
                        self.paseo.agents[self.parent]["labels"] = {router.SCOPE: "leaf-scope"}

            self.prompt.write_text("Delta when parent becomes a leaf", encoding="utf-8")
            self.paseo.hook = turn_parent_into_leaf
            try:
                with self.assertRaisesRegex(router.Blocked, "leaf cannot delegate"):
                    self.run_cmd(
                        "dispatch",
                        "diff-review-agent",
                        "--delta",
                        "1",
                        "--full-prompt-file",
                        str(self.full),
                        session=self.parent,
                        workspace="target-a",
                    )
            finally:
                self.paseo.hook = None
            self.assertEqual(len(self.paseo.steps("send_agent_prompt")), 1)

    def test_advisor_does_not_get_new_reviewer_model_check(self):
        with patch.dict(os.environ, {}, clear=True):
            pending = self.run_cmd(
                "dispatch", "advisor", "--await-notify", session=self.parent, workspace="parent-ws", task="ADV-1"
            )
            self.assertEqual(pending["action"], "subscribe")
            child = pending["agent"]
            task_pending = self.state["tasks"][router.digest("parent-ws", "ADV-1")]["pending"]
            self.assertNotIn("expectedModel", task_pending)
            self.assertNotIn("expectedProvider", task_pending)
            self.paseo.subscribed = True
            self.paseo.agents[child]["model"] = "other-model"
            sent = self.run_cmd(
                "recover", "advisor", session=self.parent, workspace="parent-ws", task="ADV-1"
            )
            self.assertEqual((sent["action"], sent["agent"]), ("create", child))

    def test_cross_workspace_cancel_subscription_for_closed_reviewer(self):
        with patch.dict(os.environ, {}, clear=True):
            pending = self.run_cmd(
                "dispatch",
                "diff-review-agent",
                "--await-notify",
                session=self.parent,
                workspace="target-a",
                task="TASK-CANCEL",
            )
            self.assertEqual(pending["action"], "subscribe")
            child = pending["agent"]
            self.paseo.agents[child]["status"] = "closed"

            with self.assertRaises(router.Blocked):
                self.run_cmd(
                    "recover",
                    "diff-review-agent",
                    "--cancel-subscription",
                    child,
                    session=self.other_parent,
                    workspace="target-a",
                    task="TASK-CANCEL",
                )
            with self.assertRaises(router.Blocked):
                self.run_cmd(
                    "recover",
                    "diff-review-agent",
                    "--cancel-subscription",
                    child,
                    session=self.parent,
                    workspace="target-b",
                    task="TASK-CANCEL",
                )
            result = self.run_cmd(
                "recover",
                "diff-review-agent",
                "--cancel-subscription",
                child,
                session=self.parent,
                workspace="target-a",
                task="TASK-CANCEL",
            )
            self.assertEqual(result, {"action": "cancelled", "agent": child, "sent": False})
            self.assertNotIn("pending", self.state["tasks"][router.digest("target-a", "TASK-CANCEL")])
            self.prompt.write_text("Fresh cross-repo review brief", encoding="utf-8")
            fresh = self.run_cmd(
                "dispatch",
                "diff-review-agent",
                session=self.parent,
                workspace="target-a",
                task="TASK-CANCEL",
            )
            self.assertEqual(fresh["action"], "create")
            self.assertNotEqual(fresh["agent"], child)

    def test_cancel_subscription_persists_through_entry_for_nested_caller(self):
        cache = self.root / "cache"
        impl_uuid = "40000000-0000-4000-8000-000000000002"

        def uuid_impl(aid, args):
            row = self.paseo.agents.pop(aid)
            row["agentId"] = impl_uuid
            self.paseo.agents[impl_uuid] = row
            return {
                "agentId": impl_uuid,
                "workspaceId": args["workspaceId"],
                "parentAgentId": args.get("callerAgentId"),
            }

        with patch("paseo_flow.paseo_transport.call", self.paseo), patch.dict(os.environ, {}, clear=True):
            self.paseo.create_override = uuid_impl
            impl_args = cli.parser().parse_args(
                [
                    "dispatch",
                    "implementer",
                    "--session",
                    self.parent,
                    "--workspace",
                    "parent-ws",
                    "--task",
                    "TASK-NESTED",
                    "--prompt-file",
                    str(self.prompt),
                ]
            )
            impl_out, impl_code = router.entry(impl_args, cache, cli.private_directory)
            self.paseo.create_override = None
            self.assertEqual(impl_code, 0, impl_out)
            impl = impl_out["agent"]
            self.assertEqual(impl, impl_uuid)
            sub_task = router.subtask_prefix("parent-ws", "TASK-NESTED", impl) + "lookup"

            sub_args = cli.parser().parse_args(
                [
                    "dispatch",
                    "reader",
                    "--await-notify",
                    "--session",
                    impl,
                    "--workspace",
                    "parent-ws",
                    "--task",
                    sub_task,
                    "--prompt-file",
                    str(self.prompt),
                ]
            )
            sub_out, sub_code = router.entry(sub_args, cache, cli.private_directory)
            self.assertEqual(sub_code, 0, sub_out)
            self.assertEqual(sub_out["action"], "subscribe")
            child = sub_out["agent"]
            first_key = self.paseo.steps("create_agent")[-1]["labels"][router.REQUEST]
            self.assertEqual(self.paseo.agents[child]["status"], "idle")

            cancel_args = cli.parser().parse_args(
                [
                    "recover",
                    "reader",
                    "--session",
                    impl,
                    "--workspace",
                    "parent-ws",
                    "--task",
                    sub_task,
                    "--prompt-file",
                    str(self.prompt),
                    "--cancel-subscription",
                    child,
                ]
            )
            cancel_out, cancel_code = router.entry(cancel_args, cache, cli.private_directory)
            self.assertEqual(
                (cancel_code, cancel_out),
                (0, {"ok": True, "action": "cancelled", "agent": child, "sent": False}),
            )
            journal = json.loads(
                (cache / "routing" / f"{router.digest(None, None)}.json").read_text(encoding="utf-8")
            )
            task_entry = journal["tasks"][router.digest("parent-ws", sub_task)]
            self.assertNotIn("pending", task_entry)
            self.assertEqual(next(iter(task_entry["frames"].values()))["cancelled"], [child])
            self.assertNotIn(child, journal["workers"])
            self.assertNotIn(child, journal["dispatchRecords"])

            # Even with the cancelled child still live and identical brief, a new child is created with a rotated key.
            next_args = cli.parser().parse_args(
                [
                    "dispatch",
                    "reader",
                    "--session",
                    impl,
                    "--workspace",
                    "parent-ws",
                    "--task",
                    sub_task,
                    "--prompt-file",
                    str(self.prompt),
                ]
            )
            next_out, next_code = router.entry(next_args, cache, cli.private_directory)
            self.assertEqual(next_code, 0, next_out)
            self.assertEqual(next_out["action"], "create")
            self.assertNotEqual(next_out["agent"], child)
            self.assertNotEqual(
                self.paseo.steps("create_agent")[-1]["labels"][router.REQUEST],
                first_key,
            )


class CrossWorkspaceImplementerTests(unittest.TestCase):
    def setUp(self):
        RoutingTests.setUp(self)
        self.paseo = CrossPaseo()
        self.paseo.add("Reader", "pi", "vendor/reader-a")
        self.paseo.add("Advisor", "codex", "model-review-a")
        self.paseo.add("Implementer", "antigravity", "gemini-example-impl", modeId="full-access")
        self.paseo.add("Fallback Implementer", "pi", "vendor/impl-b", modeId="full-access")
        self.paseo.add("Fast Implementer", "antigravity", "gemini-example-fast", modeId="full-access")
        self.paseo.add(
            "Complex Implementer", "antigravity", "gemini-example-complex", modeId="full-access"
        )
        self.paseo.add("Small Implementer", "pi", "vendor/small-1", modeId="full-access")
        self.paseo.add("Reviewer", "codex", "model-review-a", modeId="auto-review")
        for role in ("advisor", "plan-check-agent", "implementation-agent"):
            (self.root / f"{role}.md").write_text(
                f"---\nmodel: ignored\n---\nBody for {role}\n", encoding="utf-8"
            )
        self.parent = "20000000-0000-4000-8000-000000000001"
        self.other_parent = "20000000-0000-4000-8000-000000000002"
        self.paseo.agents[self.parent] = dict(
            agentId=self.parent,
            workspaceId="parent-ws",
            status="idle",
            labels={},
            provider="antigravity",
            model="gemini-example-impl",
        )
        self.paseo.agents[self.other_parent] = dict(
            agentId=self.other_parent,
            workspaceId="parent-b",
            status="idle",
            labels={},
            provider="antigravity",
            model="gemini-example-impl",
        )
        self.paseo.workspaces = [
            dict(workspaceId="parent-ws", cwd="/parent", background=False),
            dict(workspaceId="parent-b", cwd="/parent-b", background=False),
            dict(workspaceId="target-a", cwd="/target-a", background=False),
            dict(workspaceId="target-b", cwd="/target-b", background=False),
        ]
        self._next_uuid = 10

    def _uuid_create(self, aid, args):
        new_id = f"20000000-0000-4000-8000-{self._next_uuid:012d}"
        self._next_uuid += 1
        row = self.paseo.agents.pop(aid)
        row["agentId"] = new_id
        self.paseo.agents[new_id] = row
        return {
            "agentId": new_id,
            "workspaceId": args["workspaceId"],
            "parentAgentId": args.get("callerAgentId"),
        }

    def run_cmd(
        self,
        command,
        role,
        *extra,
        session=None,
        workspace="target-a",
        task="IMPL-1",
        prompt_file=None,
        policy=None,
    ):
        argv = [command, role, "--workspace", workspace, "--task", task]
        if session is not None:
            argv += ["--session", session]
        if command != "select-profile":
            argv += ["--prompt-file", str(prompt_file or self.prompt)]
        if policy is None:
            p = cli.parser()
        else:
            p = cli.Parser(prog="paseo-flow", allow_abbrev=False)
            commands = p.add_subparsers(dest="command", required=True)
            router.add_commands(commands, policy=policy)
        args = p.parse_args([*argv, *extra])
        return router.Router(self.paseo, self.state, lambda: None, self.now, policy=policy).run(args)

    def test_cross_workspace_dispatch_prepare_notify_await_notify_recover_and_reuse_all_roles(self):
        cases = (
            ("implementer", "Implementer", True, True),
            ("implementation-agent", "Implementer", True, False),
            ("fast-implementer", "Fast Implementer", True, True),
            ("complex-implementer", "Complex Implementer", True, False),
            ("small-implementer", "Small Implementer", False, True),
        )
        for role, expected_profile, is_delegating, use_env in cases:
            with self.subTest(role=role, use_env=use_env):
                self.paseo.subscribed = False
                self.paseo.create_override = self._uuid_create
                task = f"TASK-{role}"
                env = {"PASEO_AGENT_ID": self.parent} if use_env else {}
                session = "alias" if use_env else self.parent
                self.prompt.write_text(f"Initial brief for {role}", encoding="utf-8")
                with patch.dict(os.environ, env, clear=True):
                    dry = self.run_cmd("dispatch", role, "--dry-run", session=session, task=task)
                    self.assertEqual(dry["action"], "create")
                    self.assertEqual(dry["profile"], expected_profile)
                    self.assertTrue(dry["dry_run"])

                    prepared = self.run_cmd("dispatch", role, "--prepare-notify", session=session, task=task)
                    self.assertEqual(prepared["action"], "create")
                    self.assertEqual(prepared["handoff"], {"next": "--await-notify"})
                    if is_delegating:
                        self.assertIn("- Workspace (same workspace only): target-a", prepared["turnGuard"])
                        self.assertNotIn("parent-ws", prepared["turnGuard"])
                    else:
                        self.assertIn(router.LEAF, prepared["turnGuard"])

                    pending = self.run_cmd("dispatch", role, "--await-notify", session=session, task=task)
                    self.assertEqual(pending["action"], "subscribe")
                    self.assertFalse(pending["sent"])
                    child = pending["agent"]
                    self.assertEqual(self.paseo.agents[child]["workspaceId"], "target-a")
                    self.assertEqual(self.paseo.agents[child]["parentAgentId"], self.parent)

                    self.paseo.subscribed = True
                    created = self.run_cmd("recover", role, session=session, task=task)
                    self.assertEqual((created["action"], created["agent"]), ("create", child))
                    rec = self.state["dispatchRecords"][child]
                    self.assertEqual(rec["workspace"], "target-a")
                    self.assertEqual(rec["rootWorkspace"], "parent-ws")
                    self.assertEqual(rec["root"], self.parent)
                    self.assertEqual(rec["depth"], 1)

                    send_prompt = self.paseo.steps("send_agent_prompt")[-1]["prompt"]
                    if is_delegating:
                        prefix = router.subtask_prefix("target-a", task, child)
                        self.assertIn("- Workspace (same workspace only): target-a", send_prompt)
                        self.assertIn(prefix, send_prompt)
                        self.assertNotIn("parent-ws", send_prompt)
                    else:
                        self.assertNotIn("Bounded two-level delegation authorized", send_prompt)

                    self.paseo.subscribed = False
                    self.prompt.write_text(f"Follow-up brief for {role}", encoding="utf-8")
                    sub_reuse = self.run_cmd("dispatch", role, "--await-notify", session=session, task=task)
                    self.assertEqual((sub_reuse["action"], sub_reuse["agent"]), ("subscribe", child))

                    self.paseo.subscribed = True
                    reused = self.run_cmd("recover", role, session=session, task=task)
                    self.assertEqual((reused["action"], reused["agent"]), ("reuse", child))
                    self.paseo.create_override = None

    def test_cross_workspace_implementer_recovery_revalidates_and_cancels(self):
        self.paseo.create_override = self._uuid_create
        with patch.dict(os.environ, {}, clear=True):
            pending = self.run_cmd(
                "dispatch", "implementer", "--await-notify", session=self.parent, task="IMPL-REV"
            )
            self.assertEqual(pending["action"], "subscribe")
            child = pending["agent"]
            self.paseo.subscribed = True

            with self.assertRaises(router.Blocked):
                self.run_cmd("recover", "implementer", session=self.other_parent, task="IMPL-REV")
            with self.assertRaises(router.Blocked):
                self.run_cmd(
                    "recover", "implementer", session=self.parent, workspace="target-b", task="IMPL-REV"
                )

            self.paseo.agents[self.parent]["status"] = "closed"
            with self.assertRaises(router.Blocked):
                self.run_cmd("recover", "implementer", session=self.parent, task="IMPL-REV")
            self.paseo.agents[self.parent]["status"] = "idle"

            self.paseo.workspaces[2]["background"] = True
            with self.assertRaisesRegex(router.Blocked, "target workspace unavailable"):
                self.run_cmd("recover", "implementer", session=self.parent, task="IMPL-REV")
            self.paseo.workspaces[2]["background"] = False

            self.paseo.agents[child]["workspaceId"] = "target-b"
            with self.assertRaises(router.Blocked):
                self.run_cmd("recover", "implementer", session=self.parent, task="IMPL-REV")
            self.paseo.agents[child]["workspaceId"] = "target-a"

            self.paseo.agents[child]["parentAgentId"] = self.other_parent
            with self.assertRaises(router.Blocked):
                self.run_cmd("recover", "implementer", session=self.parent, task="IMPL-REV")
            self.paseo.agents[child]["parentAgentId"] = self.parent

            self.paseo.agents[child]["model"] = "drifted-model"
            with self.assertRaisesRegex(router.Blocked, "model mismatch"):
                self.run_cmd("recover", "implementer", session=self.parent, task="IMPL-REV")
            self.paseo.agents[child]["model"] = "gemini-example-impl"

            self.paseo.agents[child]["provider"] = "wrong-provider"
            with self.assertRaisesRegex(router.Blocked, "provider mismatch"):
                self.run_cmd("recover", "implementer", session=self.parent, task="IMPL-REV")
            self.paseo.agents[child]["provider"] = "antigravity"

            routes_path = self.root / "routes.json"
            routes_path.write_text('{"implementer":["Fallback Implementer"]}', encoding="utf-8")
            with self.assertRaisesRegex(router.Blocked, "no longer eligible"):
                self.run_cmd("recover", "implementer", session=self.parent, task="IMPL-REV")
            routes_path.unlink()

            cancelled = self.run_cmd(
                "recover", "implementer", "--cancel-subscription", child, session=self.parent, task="IMPL-REV"
            )
            self.assertEqual(cancelled, {"action": "cancelled", "agent": child, "sent": False})
            self.assertEqual(self.paseo.steps("send_agent_prompt"), [])

            # Create recovery and confirmed-not-sent send recovery.
            self.paseo.timeout = "create_agent"
            with self.assertRaisesRegex(router.Blocked, "outcome uncertain"):
                self.run_cmd(
                    "dispatch", "implementer", "--await-notify", session=self.parent, task="IMPL-CR"
                )
            self.paseo.timeout = None
            labels = self.paseo.steps("create_agent")[-1]["labels"]
            empty_id = "20000000-0000-4000-8000-000000000077"
            self.paseo.agents[empty_id] = dict(
                agentId=empty_id,
                workspaceId="target-a",
                parentAgentId=self.parent,
                labels=labels,
                provider="antigravity",
                model="gemini-example-impl",
                status="idle",
                waitingOn=0,
                lastUserMessageAt=None,
            )
            recovered = self.run_cmd("recover", "implementer", session=self.parent, task="IMPL-CR")
            self.assertEqual((recovered["action"], recovered["agent"]), ("create", empty_id))

            self.paseo.timeout = "send_agent_prompt"
            with self.assertRaisesRegex(router.Blocked, "outcome uncertain"):
                self.run_cmd("dispatch", "implementer", session=self.parent, task="IMPL-SEND")
            self.paseo.timeout = None
            send_child = self.paseo.steps("send_agent_prompt")[-1]["agentId"]
            self.paseo.agents[send_child]["model"] = "mutated"
            with self.assertRaisesRegex(router.Blocked, "model mismatch"):
                self.run_cmd(
                    "dispatch", "implementer", "--confirmed-not-sent", session=self.parent, task="IMPL-SEND"
                )
            self.paseo.agents[send_child]["model"] = "gemini-example-impl"
            retried = self.run_cmd(
                "dispatch", "implementer", "--confirmed-not-sent", session=self.parent, task="IMPL-SEND"
            )
            self.assertEqual((retried["action"], retried["agent"]), ("create", send_child))
        self.paseo.create_override = None

    def test_cross_workspace_implementer_helpers_bound_to_target_workspace(self):
        self.paseo.create_override = self._uuid_create
        self.paseo.workspaces[0]["background"] = True
        with patch.dict(os.environ, {}, clear=True):
            impl_out = self.run_cmd("dispatch", "implementer", session=self.parent, task="IMPL-2L")
            impl = impl_out["agent"]
            prefix = router.subtask_prefix("target-a", "IMPL-2L", impl)
            send_prompt = self.paseo.steps("send_agent_prompt")[-1]["prompt"]
            self.assertIn(prefix, send_prompt)
            self.assertIn("- Workspace (same workspace only): target-a", send_prompt)
            self.assertNotIn("parent-ws", send_prompt)

            # Helpers in the implementer's own target workspace succeed even with a background root workspace.
            reader = self.run_cmd(
                "dispatch", "reader", session=impl, workspace="target-a", task=f"{prefix}docs"
            )
            self.assertEqual(self.paseo.agents[reader["agent"]]["workspaceId"], "target-a")
            self.assertEqual(self.paseo.agents[reader["agent"]]["parentAgentId"], impl)
            self.assertEqual(self.state["dispatchRecords"][reader["agent"]]["depth"], 2)

            small = self.run_cmd(
                "dispatch", "small-implementer", session=impl, workspace="target-a", task=f"{prefix}patch"
            )
            self.assertEqual(self.paseo.agents[small["agent"]]["workspaceId"], "target-a")
            self.assertEqual(self.state["dispatchRecords"][small["agent"]]["depth"], 2)

            # Cross-workspace attempts from the first-level implementer are blocked.
            with self.assertRaisesRegex(router.Blocked, "unavailable in requested workspace"):
                self.run_cmd(
                    "dispatch", "reader", session=impl, workspace="parent-ws", task=f"{prefix}escape"
                )
            for bad_ws in ("parent-ws", "target-b"):
                with self.subTest(bad_ws=bad_ws), self.assertRaisesRegex(
                    router.Blocked, "unavailable in requested workspace"
                ):
                    self.run_cmd(
                        "dispatch",
                        "small-implementer",
                        session=impl,
                        workspace=bad_ws,
                        task=f"{prefix}escape",
                    )
            for disallowed in (*sorted(router.DELEGATING_IMPLEMENTERS), *router.REVIEWER_ROLES):
                extra = ("--frame", "f1") if disallowed in router.REVIEWS else ()
                with self.subTest(disallowed=disallowed), self.assertRaisesRegex(
                    router.Blocked, "leaf cannot delegate"
                ):
                    self.run_cmd(
                        "dispatch",
                        disallowed,
                        *extra,
                        session=impl,
                        workspace="target-b",
                        task=f"{prefix}bad",
                    )

            # Level-2 small-implementer cannot dispatch across workspaces or at depth 3.
            with self.assertRaisesRegex(router.Blocked, "unavailable in requested workspace"):
                self.run_cmd(
                    "dispatch",
                    "small-implementer",
                    session=small["agent"],
                    workspace="target-b",
                    task="DEPTH3",
                )

            # Target workspace becoming background blocks sub-delegation.
            self.paseo.workspaces[2]["background"] = True
            with self.assertRaisesRegex(router.Blocked, "target workspace unavailable"):
                self.run_cmd(
                    "dispatch", "reader", session=impl, workspace="target-a", task=f"{prefix}bg"
                )
            self.paseo.workspaces[2]["background"] = False

            # Root moving to a different workspace blocks sub-delegation and strips delegation grant on reuse.
            self.paseo.agents[self.parent]["workspaceId"] = "parent-b"
            with self.assertRaisesRegex(router.Blocked, "root coordinator unavailable in requested workspace"):
                self.run_cmd(
                    "dispatch", "reader", session=impl, workspace="target-a", task=f"{prefix}moved"
                )
            self.prompt.write_text("Follow-up after root moved", encoding="utf-8")
            reuse_preview = self.run_cmd("dispatch", "implementer", "--dry-run", session=self.parent, task="IMPL-2L")
            self.assertEqual((reuse_preview["action"], reuse_preview["agent"]), ("reuse", impl))
            self.assertIn(router.LEAF, reuse_preview["turnGuard"])
            self.paseo.agents[self.parent]["workspaceId"] = "parent-ws"
        self.paseo.create_override = None

    def test_moved_first_level_implementer_cannot_dispatch_helpers_into_old_workspace(self):
        self.paseo.create_override = self._uuid_create
        with patch.dict(os.environ, {}, clear=True):
            impl_out = self.run_cmd("dispatch", "implementer", session=self.parent, task="IMPL-MOVED")
            impl = impl_out["agent"]
            prefix = router.subtask_prefix("target-a", "IMPL-MOVED", impl)
            creates_before = len(self.paseo.steps("create_agent"))

            # Move the managed first-level implementer from target-a to target-b while keeping labels/parent.
            self.paseo.agents[impl]["workspaceId"] = "target-b"
            for role in ("small-implementer", "reader"):
                with self.subTest(mode="moved-row", role=role), self.assertRaisesRegex(
                    router.Blocked, "unavailable in requested workspace"
                ):
                    self.run_cmd(
                        "dispatch", role, session=impl, workspace="target-a", task=f"{prefix}h1"
                    )
            with self.assertRaisesRegex(router.Blocked, "delegating caller cannot cross workspaces"):
                self.run_cmd(
                    "dispatch", "small-implementer", session=impl, workspace="target-b", task=f"{prefix}h2"
                )
            self.paseo.agents[impl]["workspaceId"] = "target-a"

            # Snapshot-only move (list_agents still reports target-a, get_agent_status reports target-b).
            self.paseo.status_overrides[impl] = dict(
                status="idle",
                snapshot=dict(
                    id=impl,
                    provider="antigravity",
                    model="gemini-example-impl",
                    parentAgentId=self.parent,
                    workspaceId="target-b",
                    archived=False,
                ),
            )
            try:
                for role in ("small-implementer", "reader"):
                    with self.subTest(mode="moved-snap", role=role), self.assertRaisesRegex(
                        router.Blocked, "unavailable in requested workspace"
                    ):
                        self.run_cmd(
                            "dispatch", role, session=impl, workspace="target-a", task=f"{prefix}h3"
                        )
            finally:
                self.paseo.status_overrides.pop(impl, None)
            self.assertEqual(len(self.paseo.steps("create_agent")), creates_before)
        self.paseo.create_override = None

    def test_cross_workspace_rejects_non_root_and_invalid_targets_for_implementers(self):
        child_parent = "20000000-0000-4000-8000-000000000099"
        child_label = "20000000-0000-4000-8000-000000000098"
        self.paseo.agents[child_parent] = dict(
            agentId=child_parent,
            workspaceId="parent-ws",
            status="idle",
            labels={},
            parentAgentId=self.parent,
            provider="antigravity",
            model="gemini-example-impl",
        )
        self.paseo.agents[child_label] = dict(
            agentId=child_label,
            workspaceId="parent-ws",
            status="idle",
            labels={"paseo.parent-agent-id": self.parent},
            provider="antigravity",
            model="gemini-example-impl",
        )
        with patch.dict(os.environ, {}, clear=True):
            for role in sorted(router.IMPLEMENTER_ROLES):
                for bad_caller in (child_parent, child_label):
                    with self.subTest(role=role, caller=bad_caller):
                        with self.assertRaisesRegex(router.Blocked, "must not have a parent"):
                            self.run_cmd("dispatch", role, "--dry-run", session=bad_caller, task="NONROOT")
                for label, workspaces in (
                    ("background", [dict(workspaceId="parent-ws", cwd="/parent"), dict(workspaceId="target-a", cwd="/a", background=True)]),
                    ("missing", [dict(workspaceId="parent-ws", cwd="/parent")]),
                    ("archived", [dict(workspaceId="parent-ws", cwd="/parent"), dict(workspaceId="target-a", cwd="/a", archivedAt=1)]),
                ):
                    with self.subTest(role=role, target=label):
                        self.paseo.workspaces = workspaces
                        with self.assertRaisesRegex(router.Blocked, "target workspace unavailable"):
                            self.run_cmd("dispatch", role, "--dry-run", session=self.parent, task="BADWS")
                self.paseo.workspaces = [
                    dict(workspaceId="parent-ws", cwd="/parent", background=False),
                    dict(workspaceId="target-a", cwd="/target-a", background=False),
                ]
        self.assertEqual(self.paseo.steps("create_agent"), [])

    def test_cross_workspace_rejects_reader_advisor_and_writer_roles(self):
        custom_policy = replace(
            router.DEFAULT_POLICY,
            routes={
                **router.DEFAULT_POLICY.routes,
                "notion-writer": ("Implementer",),
                "wiki-writer": ("Implementer",),
                "contract-writer": ("Implementer",),
            },
        )
        with patch.dict(os.environ, {}, clear=True):
            for role in ("reader", "Explore", "advisor", "plan-check-agent"):
                with self.subTest(role=role), self.assertRaisesRegex(
                    router.Blocked, "unavailable in requested workspace"
                ):
                    self.run_cmd("dispatch", role, "--dry-run", session=self.parent, task="BLOCKED")
            for role in ("notion-writer", "wiki-writer", "contract-writer"):
                with self.subTest(role=role), self.assertRaisesRegex(
                    router.Blocked, "unavailable in requested workspace"
                ):
                    self.run_cmd(
                        "dispatch",
                        role,
                        "--dry-run",
                        session=self.parent,
                        task="BLOCKED",
                        policy=custom_policy,
                    )
        self.assertEqual(self.paseo.steps("create_agent"), [])


if __name__ == "__main__":
    unittest.main()
