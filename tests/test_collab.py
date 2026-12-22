"""Collaboration through the public parser, router, and locked journal."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import fcntl
import io
import json
import os
from pathlib import Path
from threading import Event
import unittest
from unittest.mock import patch
from uuid import UUID

from paseo_flow import cli, router
from test_router import Paseo


class UUIDPaseo(Paseo):
    def __call__(self, tool, **args):
        result = super().__call__(tool, **args)
        if tool == "create_agent":
            temporary = result["agentId"]
            agent = str(UUID(int=len(self.agents)))
            self.agents[agent] = {**self.agents.pop(temporary), "agentId": agent}
            return {"agentId": agent}
        return result


class CollaborationTests(unittest.TestCase):
    def setUp(self):
        from tempfile import TemporaryDirectory

        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.directory = Path(folder.name)
        self.brief = self.directory / "brief"
        self.brief.write_text("Project｜Investigate the issue\n\nPrivate prompt body.", encoding="utf-8")
        self.paseo = UUIDPaseo()
        self.paseo.add("Implementer", "codex", "example")
        self.paseo.add("Reviewer", "codex", "review-example")
        self.paseo.add("Fallback Reviewer", "codex", "fallback-example")
        self.root = str(UUID(int=1))
        self.other = str(UUID(int=100))
        for agent in (self.root, self.other):
            self.paseo.agents[agent] = {
                "agentId": agent, "workspaceId": "work", "status": "idle", "labels": {},
            }
        self.transport = self.paseo
        self.policy = replace(
            router.DEFAULT_POLICY, transport_loader=lambda: self.transport,
            routes_path_fn=lambda: self.directory / "routes.json",
            role_prompt_fn=lambda _role: None, config_stamp_fn=lambda: {},
        )
        env = patch.dict(os.environ, {}, clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.implementer = self.dispatch("implementation-agent", "implementation")["agent"]
        self.reviewer = self.dispatch("diff-review-agent", "review", "--frame", "branch@one")["agent"]

    def entry(self, *argv):
        return router.entry(cli.parser().parse_args(argv), self.directory, cli.private_directory,
                            policy=self.policy)[0]

    def dispatch(self, role, task, *extra, sender=None, workspace="work", ok=True):
        result = self.entry("dispatch", role, "--workspace", workspace, "--session", sender or self.root,
                            "--task", task, "--prompt-file", str(self.brief), *extra)
        self.assertEqual(result["ok"], ok, result)
        return result

    def call(self, action, sender, *extra, workspace="work", ok=True):
        result = self.entry("collab", action, "--workspace", workspace, "--session", sender, *extra)
        self.assertEqual(result["ok"], ok, result)
        return result

    def pair(self, *, sender=None, task="implementation", frame="branch@one",
             implementer=None, reviewer=None, ok=True):
        return self.call(
            "pair", sender or self.root, "--task", task, "--review-task", "review", "--frame", frame,
            "--implementer", implementer or self.implementer, "--reviewer", reviewer or self.reviewer,
            ok=ok,
        )

    def send(self, pair, sender, kind, request, *, issue="ISSUE-1", prompt=None, ok=True, extra=()):
        issue_args = ["--issue", issue] if issue is not None else []
        return self.call("send", sender, "--pair", pair, "--kind", kind, "--request-id", request,
                         "--prompt-file", prompt or str(self.brief), *issue_args, *extra, ok=ok)

    def journal(self):
        path = self.directory / "routing" / f"{router.digest(None, None)}.json"
        return path, json.loads(path.read_text())

    def change_state(self, edit):
        path, journal = self.journal()
        edit(journal)
        path.write_text(json.dumps(journal), encoding="utf-8")

    def test_round_trip_discovery_stdin_structured_body_and_completion(self):
        self.call("status", self.reviewer, ok=False)
        pair = self.pair()["pairId"]
        self.assertEqual(self.pair(), {"ok": True, "pairId": pair, "action": "already-paired"})
        self.assertEqual(self.call("status", self.reviewer), {"ok": True, "pairId": pair})
        self.assertEqual(self.call("status", self.implementer), {"ok": True, "pairId": pair})
        self.call("status", self.root, ok=False)
        self.call("status", self.other, ok=False)
        self.call("status", self.reviewer, workspace="other", ok=False)
        for _ in range(2):
            with patch("sys.stdin", io.StringIO("Checks｜Fix the mismatch\n\n```md\n# Example\n```\n")):
                result = self.send(pair, self.reviewer, "finding", "finding-1", prompt="-")
        self.assertEqual(result["action"], "already-sent")
        delivery = self.paseo.steps("send_agent_prompt")[-1]
        self.assertEqual(delivery["agentId"], self.implementer)
        self.assertEqual(delivery["callerAgentId"], self.reviewer)
        self.assertEqual(delivery["activeTurnBehavior"], "steer")
        self.assertEqual(delivery["prompt"].splitlines()[0], "Checks｜Fix the mismatch")
        self.assertIn("Do not delegate", delivery["prompt"])
        self.assertIn("--kind evidence", delivery["prompt"])
        self.assertIn("--prompt-file -", delivery["prompt"])
        self.assertTrue(delivery["prompt"].endswith("```md\n# Example\n```\n"))
        self.send(pair, self.reviewer, "finding", "finding-1", ok=False)
        self.send(pair, self.implementer, "evidence", "evidence-1", extra=("--behavior", "queue"))
        delivery = self.paseo.steps("send_agent_prompt")[-1]
        self.assertEqual(delivery["agentId"], self.reviewer)
        self.assertEqual(delivery["activeTurnBehavior"], "queue")
        self.assertIn("Stay read-only", delivery["prompt"])
        self.assertIn("--kind complete", delivery["prompt"])
        self.send(pair, self.reviewer, "resolved", "resolved-1")
        self.send(pair, self.reviewer, "complete", "completion", issue=None)
        self.assertEqual(self.paseo.steps("send_agent_prompt")[-1]["agentId"], self.root)
        result = self.call("status", self.root, "--pair", pair)
        self.assertEqual(result["state"], "completed")
        self.assertEqual(result["issues"], {"ISSUE-1": {"state": "resolved", "round": 1}})
        self.assertEqual([message["kind"] for message in result["events"]],
                         ["finding", "evidence", "resolved", "complete"])
        path, _ = self.journal()
        self.assertNotIn("Private prompt body.", path.read_text())
        self.assertNotIn("# Example", path.read_text())
        self.assertNotIn("fingerprint", json.dumps(result))

    def test_two_round_cap_and_issue_order(self):
        pair = self.pair()["pairId"]
        self.send(pair, self.reviewer, "finding", "f1")
        self.send(pair, self.reviewer, "finding", "f2", ok=False)
        self.send(pair, self.reviewer, "resolved", "r", ok=False)
        self.send(pair, self.reviewer, "complete", "c", issue=None, ok=False)
        self.send(pair, self.implementer, "evidence", "e1")
        self.send(pair, self.reviewer, "finding", "f2")
        self.send(pair, self.implementer, "evidence", "e2")
        receipt = self.send(pair, self.reviewer, "finding", "f3")
        self.assertEqual(receipt["kind"], "escalate")
        self.assertEqual(self.paseo.steps("send_agent_prompt")[-1]["agentId"], self.root)
        status = self.call("status", self.root, "--pair", pair)
        self.assertEqual(status["state"], "escalated")
        self.assertEqual(status["issues"]["ISSUE-1"]["round"], 2)
        self.send(pair, self.reviewer, "finding", "f4", issue="NEW", ok=False)

    def test_role_scope_parent_and_revocation(self):
        wrong = self.dispatch("implementer", "unrelated")["agent"]
        child_task = router.subtask_prefix("work", "implementation", self.implementer) + "sub"
        delegated = self.dispatch("small-implementer", child_task, sender=self.implementer)["agent"]
        self.pair(sender=self.other, ok=False)
        self.pair(sender=self.implementer, ok=False)
        self.pair(implementer=wrong, ok=False)
        self.pair(implementer=delegated, task=child_task, ok=False)
        self.pair(reviewer=wrong, ok=False)
        self.pair(frame="wrong-frame", ok=False)
        self.pair(reviewer=self.implementer, ok=False)
        pair = self.pair()["pairId"]
        self.send(pair, self.other, "finding", "foreign", ok=False)
        self.send(pair, self.root, "finding", "main-send", ok=False)
        self.send(pair, self.implementer, "finding", "wrong-role", ok=False)
        self.send(pair, self.reviewer, "evidence", "wrong-role", ok=False)
        self.call("close", self.reviewer, "--pair", pair, ok=False)
        with patch.dict(os.environ, {"PASEO_AGENT_ID": self.implementer}):
            self.send(pair, self.reviewer, "finding", "identity-conflict", ok=False)
        self.paseo.agents[self.reviewer]["parentAgentId"] = self.other
        self.call("status", self.reviewer, ok=False)
        self.send(pair, self.implementer, "escalate", "changed-parent", issue=None, ok=False)
        self.call("close", self.root, "--pair", pair)
        self.paseo.agents[self.reviewer]["parentAgentId"] = self.root
        self.send(pair, self.reviewer, "finding", "closed", ok=False)
        self.pair(ok=False)

    def test_live_labels_retired_pending_ambiguous_and_changed_receipts(self):
        pair = self.pair()["pairId"]
        def blocked():
            self.send(pair, self.reviewer, "finding", "finding", ok=False)
            self.call("status", self.reviewer, ok=False)

        labels = self.paseo.agents[self.implementer]["labels"]
        labels["paseo-flow-extra"] = "changed"
        blocked()
        del labels["paseo-flow-extra"]
        frame = router.digest("work", "review")
        reviewer_scope = self.paseo.agents[self.reviewer]["labels"][router.SCOPE]

        def set_frame(state, key, value):
            state["tasks"][frame]["frames"][reviewer_scope][key] = value

        self.change_state(lambda state: set_frame(state, "retired", ["Reviewer"]))
        blocked()
        self.change_state(lambda state: set_frame(state, "retired", []))
        self.change_state(lambda state: state["tasks"][frame].update(pending={"stage": "send"}))
        blocked()
        self.change_state(lambda state: state["tasks"][frame].pop("pending"))
        self.change_state(lambda state: state["dispatchRecords"][self.reviewer].update(ambiguous=True))
        blocked()
        self.change_state(lambda state: state["dispatchRecords"][self.reviewer].pop("ambiguous"))
        ambiguous = self.other
        self.paseo.agents[ambiguous] = {**self.paseo.agents[self.reviewer], "workspaceId": "other"}
        blocked()
        del self.paseo.agents[ambiguous]
        self.dispatch("diff-review-agent", "review", "--frame", "branch@one", "--delta", "1")
        blocked()

    def test_uncertain_delivery_is_checkpointed_and_never_retried(self):
        pair = self.pair()["pairId"]
        sends = []

        def fail(tool, **args):
            if tool == "send_agent_prompt":
                _, state = self.journal()
                event = state["collabPairs"][pair]["events"]["failed"]
                self.assertEqual(event["deliveryStatus"], "uncertain")
                sends.append(args)
                raise RuntimeError("Private transport output")
            return self.paseo(tool, **args)

        self.transport = fail
        error = self.send(pair, self.reviewer, "finding", "failed", ok=False)
        self.assertIn("delivery uncertain", error["reason"])
        self.assertNotIn("Private", json.dumps(error))
        self.send(pair, self.reviewer, "finding", "failed", ok=False)
        self.send(pair, self.reviewer, "finding", "other", ok=False)
        self.assertEqual(len(sends), 1)
        status = self.call("status", self.root, "--pair", pair)
        self.assertEqual(status["events"][0]["deliveryStatus"], "uncertain")
        self.assertEqual(status["issues"], {})
        self.call("close", self.root, "--pair", pair)

    def test_concurrent_replay_delivers_once_and_serializes_revocation(self):
        pair = self.pair()["pairId"]
        entered, release, replaying = Event(), Event(), Event()

        def hold(tool, **args):
            if tool == "send_agent_prompt":
                entered.set()
                if not release.wait(3):
                    raise AssertionError("test did not release send")
            return self.paseo(tool, **args)

        def replay():
            replaying.set()
            return self.send(pair, self.reviewer, "finding", "concurrent")

        self.transport = hold
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(self.send, pair, self.reviewer, "finding", "concurrent")
            try:
                self.assertTrue(entered.wait(3))
                second = pool.submit(replay)
                self.assertTrue(replaying.wait(3))
                self.assertFalse(second.done())
            finally:
                release.set()
            self.assertEqual(first.result()["action"], "sent")
            self.assertEqual(second.result()["action"], "already-sent")
            entered.clear()
            release.clear()
            evidence = pool.submit(self.send, pair, self.implementer, "evidence", "second-in-flight")
            try:
                self.assertTrue(entered.wait(3))
                revocation = pool.submit(self.call, "close", self.root, "--pair", pair)
                self.assertFalse(revocation.done())
            finally:
                release.set()
            self.assertEqual(evidence.result()["action"], "sent")
            self.assertEqual(revocation.result()["action"], "closed")
        self.send(pair, self.reviewer, "resolved", "after-revocation", ok=False)
        self.assertEqual(len(self.paseo.steps("send_agent_prompt")), 4)

    def test_default_home_alias_discovers_same_pair(self):
        with patch.dict(os.environ, {"PASEO_HOME": str(Path.home() / ".paseo")}):
            pair = self.pair()["pairId"]
            self.assertEqual(self.call("status", self.reviewer)["pairId"], pair)
            self.send(pair, self.reviewer, "finding", "from-alias", extra=("--queue",))
        self.assertEqual(self.call("status", self.implementer)["pairId"], pair)

    def test_default_home_delta_invalidates_original_pair(self):
        pair = self.pair()["pairId"]
        with patch.dict(os.environ, {"PASEO_HOME": str(Path.home() / ".paseo")}):
            self.dispatch("diff-review-agent", "review", "--frame", "branch@one", "--delta", "1",
                          "--full-prompt-file", str(self.brief))
            before = len(self.paseo.steps("send_agent_prompt"))
            self.send(pair, self.reviewer, "finding", "old-binding", ok=False)
        self.call("status", self.reviewer, ok=False)
        self.send(pair, self.reviewer, "finding", "old-binding", ok=False)
        self.assertEqual(len(self.paseo.steps("send_agent_prompt")), before)

    def test_trailing_slash_delta_invalidates_original_pair(self):
        pair = self.pair()["pairId"]
        with patch.dict(os.environ, {"PASEO_HOME": f"{Path.home()}/.paseo/"}):
            self.dispatch("diff-review-agent", "review", "--frame", "branch@one", "--delta", "1",
                          "--full-prompt-file", str(self.brief))
        before = len(self.paseo.steps("send_agent_prompt"))
        self.send(pair, self.reviewer, "finding", "old-binding", ok=False)
        self.assertEqual(len(self.paseo.steps("send_agent_prompt")), before)

    def test_equivalent_paths_reuse_dispatch_and_collaboration_journal(self):
        pair = self.pair()["pairId"]
        home = Path.home() / ".paseo"
        link = self.directory / "home-link"
        link.symlink_to(home, target_is_directory=True)
        before = len(self.paseo.steps("send_agent_prompt"))
        for spelling in (str(home), f"{home}/", f"{home}/.", "~/.paseo", os.path.relpath(home), str(link)):
            with self.subTest(spelling=spelling), patch.dict(os.environ, {"PASEO_HOME": spelling}):
                dispatch = self.dispatch("diff-review-agent", "review", "--frame", "branch@one")
                self.assertEqual((dispatch["action"], dispatch["agent"]), ("already-sent", self.reviewer))
                self.assertEqual(self.call("status", self.reviewer)["pairId"], pair)
        self.assertEqual(len(self.paseo.steps("send_agent_prompt")), before)

    def test_legacy_explicit_default_pair_is_invalidated_by_unset_delta(self):
        original, _ = self.journal()
        default = str(Path.home() / ".paseo")
        explicit = original.with_name(f"{router.digest(None, default)}.json")
        original.rename(explicit)
        with patch.dict(os.environ, {"PASEO_HOME": default}):
            pair = self.pair()["pairId"]
            self.assertEqual(self.call("status", self.reviewer)["pairId"], pair)
        self.dispatch("diff-review-agent", "review", "--frame", "branch@one", "--delta", "1")
        before = len(self.paseo.steps("send_agent_prompt"))
        self.send(pair, self.reviewer, "finding", "old-binding", ok=False)
        with patch.dict(os.environ, {"PASEO_HOME": f"{default}/."}):
            self.send(pair, self.reviewer, "finding", "old-binding", ok=False)
        self.assertFalse(original.exists())
        self.assertEqual(len(self.paseo.steps("send_agent_prompt")), before)

    def test_opaque_legacy_alias_blocks_dispatch_and_send_without_rewriting_receipts(self):
        pair = self.pair()["pairId"]
        path, snapshot = self.journal()
        snapshot.pop("journalHome")
        snapshot.pop("collabPairs")
        old_stem = router.digest(None, f"{Path.home()}/.paseo/")
        legacy = path.with_name(f"{old_stem}.json")
        legacy.write_text(json.dumps({"tasks": {router.digest("work", "other"): {"pending": {"stage": "send"}}}}))
        self.assertEqual(self.call("status", self.reviewer)["pairId"], pair)
        raw = json.dumps(snapshot)
        legacy.write_text(raw)
        before = len(self.paseo.steps("send_agent_prompt"))
        result = self.send(pair, self.reviewer, "finding", "conflict", ok=False)
        self.assertIn("unclassified Paseo home journal", result["reason"])
        result = self.dispatch("diff-review-agent", "review", "--frame", "branch@one", ok=False)
        self.assertIn("unclassified Paseo home journal", result["reason"])
        self.assertEqual(legacy.read_text(), raw)
        self.assertEqual(len(self.paseo.steps("send_agent_prompt")), before)
        self.call("close", self.root, "--pair", pair)

    def test_distinct_homes_are_isolated_and_custom_alias_replays(self):
        pair = self.pair()["pairId"]
        custom = self.directory / "custom-home"
        alias = self.directory / "custom-alias"
        alias.symlink_to(custom, target_is_directory=True)
        other_daemon = UUIDPaseo()
        other_daemon.agents[self.root] = dict(self.paseo.agents[self.root])
        other_daemon.add("Reviewer", "codex", "review-example")
        self.transport = other_daemon
        with patch.dict(os.environ, {"PASEO_HOME": str(custom)}):
            self.call("status", self.reviewer, "--pair", pair, ok=False)
            self.dispatch("diff-review-agent", "review", "--frame", "branch@one")
        before = len(other_daemon.steps("send_agent_prompt"))
        with patch.dict(os.environ, {"PASEO_HOME": f"{alias}/"}):
            dispatch = self.dispatch("diff-review-agent", "review", "--frame", "branch@one")
            self.assertEqual(dispatch["action"], "already-sent")
        self.assertEqual(len(other_daemon.steps("send_agent_prompt")), before)
        self.transport = self.paseo
        self.assertEqual(self.call("status", self.reviewer)["pairId"], pair)

    def test_alternate_home_distinguishes_other_frame_from_pending_dispatch(self):
        pair = self.pair()["pairId"]
        review = self.dispatch("diff-review-agent", "review", "--frame", "branch@other")["agent"]
        primary, journal = self.journal()
        explicit = primary.with_name(f"{router.digest(None, str(Path.home() / '.paseo'))}.json")
        task = router.digest("work", "review")
        record = journal["dispatchRecords"].pop(review)
        scope = record["labels"][router.SCOPE]
        frame = journal["tasks"][task]["frames"].pop(scope)
        journal["workers"].remove(review)
        primary.write_text(json.dumps(journal))
        old_state = {"tasks": {task: {"frames": {scope: frame}}},
                     "dispatchRecords": {review: record}, "workers": [review]}
        explicit.write_text(json.dumps(old_state))
        self.assertEqual(self.call("status", self.reviewer)["pairId"], pair)
        old_state["tasks"][task]["pending"] = {"stage": "send", "owner": self.root}
        explicit.write_text(json.dumps(old_state))
        self.dispatch("diff-review-agent", "review", "--frame", "branch@one", ok=False)
        result = self.send(pair, self.reviewer, "finding", "while-pending", ok=False)
        self.assertIn("unresolved dispatch", result["reason"])

    def test_collaboration_holds_both_home_locks_through_delivery(self):
        pair = self.pair()["pairId"]

        def check_locks(tool, **args):
            if tool == "send_agent_prompt":
                for home in (None, str(Path.home() / ".paseo")):
                    stem = router.digest(None, home)
                    with (self.directory / "routing" / f"{stem}.lock").open("a") as lock:
                        with self.assertRaises(BlockingIOError):
                            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return self.paseo(tool, **args)

        self.transport = check_locks
        self.send(pair, self.reviewer, "finding", "under-locks")

    def delayed_stdin(self, pair, action):
        reading, release = Event(), Event()

        class DelayedInput(io.StringIO):
            def read(self, size=-1):
                reading.set()
                if not release.wait(5):
                    raise AssertionError("test did not release stdin")
                return super().read(size)

        with patch("sys.stdin", DelayedInput("Review｜Fix validation\n")), ThreadPoolExecutor(2) as pool:
            send = pool.submit(
                self.entry, "collab", "send", "--workspace", "work", "--session", self.reviewer,
                "--pair", pair, "--kind", "finding", "--issue", "issue", "--request-id", "delayed",
                "--prompt-file", "-",
            )
            try:
                self.assertTrue(reading.wait(3))
                pool.submit(action).result(timeout=2)
            finally:
                release.set()
            return send.result(timeout=3)

    def test_close_completes_while_send_waits_for_stdin(self):
        pair = self.pair()["pairId"]
        result = self.delayed_stdin(pair, lambda: self.call("close", self.root, "--pair", pair))
        self.assertFalse(result["ok"], result)
        self.assertIn("closed", result["reason"])
        self.assertEqual(len(self.paseo.steps("send_agent_prompt")), 2)

    def test_parent_drift_during_stdin_blocks_send(self):
        pair = self.pair()["pairId"]
        result = self.delayed_stdin(
            pair, lambda: self.paseo.agents[self.reviewer].update(parentAgentId=self.other),
        )
        self.assertFalse(result["ok"], result)
        self.assertIn("parent mismatch", result["reason"])
        self.assertEqual(len(self.paseo.steps("send_agent_prompt")), 2)

    def test_ambiguous_discovery_returns_no_pair_data(self):
        pair = self.pair()["pairId"]
        duplicate = "f" * 32
        self.change_state(lambda state: state["collabPairs"].update(
            {duplicate: state["collabPairs"][pair]},
        ))
        result = self.call("status", self.reviewer, ok=False)
        self.assertEqual(set(result), {"ok", "reason"})
        self.assertIn("no unique active collaboration", result["reason"])

    def test_explicit_escalation_only_delivers_to_main(self):
        pair = self.pair()["pairId"]
        self.paseo.calls.clear()
        receipt = self.send(pair, self.implementer, "escalate", "scope", issue=None)
        self.assertEqual(receipt["to"], "root")
        self.assertEqual(self.paseo.steps("send_agent_prompt")[0]["agentId"], self.root)
        self.assertEqual({tool for tool, _ in self.paseo.calls},
                         {"send_agent_prompt", "get_agent_status", "list_agents"})

    def test_structural_headline_preserves_opaque_body(self):
        pair = self.pair()["pairId"]
        source = "```sh\n# Raw structure\necho test\n```\n"
        with patch("sys.stdin", io.StringIO(source)):
            self.send(pair, self.reviewer, "finding", "structured", prompt="-")
        prompt = self.paseo.steps("send_agent_prompt")[-1]["prompt"]
        self.assertFalse(prompt.startswith("```"))
        self.assertLess(prompt.index("Do not delegate"), prompt.index(source))
        self.assertTrue(prompt.endswith(source))
