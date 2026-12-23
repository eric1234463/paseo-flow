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
        blocked_delta = self.dispatch("diff-review-agent", "review", "--frame", "branch@one",
                                      "--delta", "1", ok=False)
        self.assertIn("active collaboration", blocked_delta["reason"])
        self.change_state(lambda state: state["tasks"][frame]["frames"][reviewer_scope]["completed"].update(
            {router.digest("superseded"): {"action": "reuse", "profile": "Reviewer", "agent": self.reviewer}}
        ))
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
        before = len(self.paseo.steps("send_agent_prompt"))
        with patch.dict(os.environ, {"PASEO_HOME": str(Path.home() / ".paseo")}):
            blocked_delta = self.dispatch("diff-review-agent", "review", "--frame", "branch@one",
                                          "--delta", "1", "--full-prompt-file", str(self.brief), ok=False)
            self.assertIn("active collaboration", blocked_delta["reason"])
        self.assertEqual(len(self.paseo.steps("send_agent_prompt")), before)
        frame = router.digest("work", "review")
        reviewer_scope = self.paseo.agents[self.reviewer]["labels"][router.SCOPE]
        self.change_state(lambda state: state["tasks"][frame]["frames"][reviewer_scope]["completed"].update(
            {router.digest("superseded"): {"action": "reuse", "profile": "Reviewer", "agent": self.reviewer}}
        ))
        with patch.dict(os.environ, {"PASEO_HOME": str(Path.home() / ".paseo")}):
            self.send(pair, self.reviewer, "finding", "old-binding", ok=False)
        self.call("status", self.reviewer, ok=False)
        self.send(pair, self.reviewer, "finding", "old-binding", ok=False)
        self.assertEqual(len(self.paseo.steps("send_agent_prompt")), before)

    def test_trailing_slash_delta_invalidates_original_pair(self):
        pair = self.pair()["pairId"]
        before = len(self.paseo.steps("send_agent_prompt"))
        with patch.dict(os.environ, {"PASEO_HOME": f"{Path.home()}/.paseo/"}):
            blocked_delta = self.dispatch("diff-review-agent", "review", "--frame", "branch@one",
                                          "--delta", "1", "--full-prompt-file", str(self.brief), ok=False)
            self.assertIn("active collaboration", blocked_delta["reason"])
        self.assertEqual(len(self.paseo.steps("send_agent_prompt")), before)
        frame = router.digest("work", "review")
        reviewer_scope = self.paseo.agents[self.reviewer]["labels"][router.SCOPE]
        self.change_state(lambda state: state["tasks"][frame]["frames"][reviewer_scope]["completed"].update(
            {router.digest("superseded"): {"action": "reuse", "profile": "Reviewer", "agent": self.reviewer}}
        ))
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
        before = len(self.paseo.steps("send_agent_prompt"))
        blocked_delta = self.dispatch("diff-review-agent", "review", "--frame", "branch@one",
                                      "--delta", "1", ok=False)
        self.assertIn("active collaboration", blocked_delta["reason"])
        self.assertEqual(len(self.paseo.steps("send_agent_prompt")), before)
        snapshot = json.loads(explicit.read_text())
        frame = router.digest("work", "review")
        reviewer_scope = self.paseo.agents[self.reviewer]["labels"][router.SCOPE]
        snapshot["tasks"][frame]["frames"][reviewer_scope]["completed"][router.digest("superseded")] = {
            "action": "reuse", "profile": "Reviewer", "agent": self.reviewer,
        }
        explicit.write_text(json.dumps(snapshot), encoding="utf-8")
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


class BatchReviewCollaborationTests(unittest.TestCase):
    IDS = ("R1", "R2", "R3", "R4", "R5", "R6", "R7", "G1")
    S0 = "0" * 40
    S1 = "1" * 40
    S2 = "2" * 64
    S3 = "3" * 64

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
        self.reviewer = self.dispatch("diff-review-agent", "review", "--frame", "batch-v1")["agent"]

    def entry(self, *argv):
        return router.entry(cli.parser().parse_args(argv), self.directory, cli.private_directory,
                            policy=self.policy)[0]

    def dispatch(self, role, task, *extra, sender=None, workspace="work", prompt=None, ok=True):
        result = self.entry("dispatch", role, "--workspace", workspace, "--session", sender or self.root,
                            "--task", task, "--prompt-file", str(prompt or self.brief), *extra)
        self.assertEqual(result["ok"], ok, result)
        return result

    def call(self, action, sender, *extra, workspace="work", ok=True):
        result = self.entry("collab", action, "--workspace", workspace, "--session", sender, *extra)
        self.assertEqual(result["ok"], ok, result)
        return result

    def pair(self):
        return self.call(
            "pair", self.root, "--task", "implementation", "--review-task", "review", "--frame", "batch-v1",
            "--implementer", self.implementer, "--reviewer", self.reviewer,
        )["pairId"]

    def journal(self):
        path = self.directory / "routing" / f"{router.digest(None, None)}.json"
        return path, json.loads(path.read_text(encoding="utf-8"))

    def change_state(self, edit):
        path, journal = self.journal()
        edit(journal)
        path.write_text(json.dumps(journal), encoding="utf-8")

    @staticmethod
    def batch_body(snapshot, items, *, resolved=None, newline="\n"):
        payload = {"snapshot": snapshot, "items": items}
        if resolved is not None:
            payload["resolved"] = resolved
        return f"review-batch-v1{newline}{json.dumps(payload, separators=(',', ':'))}"

    @staticmethod
    def entries(ids, prefix="Detail"):
        return [{"id": item_id, "text": f"{prefix} for {item_id} (private-raw-sentinel)"} for item_id in ids]

    def send_batch(self, pair, sender, kind, request, body, *, issue=None, extra=(), ok=True):
        issue_args = ["--issue", issue] if issue is not None else []
        with patch("sys.stdin", io.StringIO(body)):
            return self.call(
                "send", sender, "--pair", pair, "--kind", kind, "--request-id", request,
                "--prompt-file", "-", *issue_args, *extra, ok=ok,
            )

    def test_eight_issue_round_trip_uses_three_sends_and_keeps_raw_private(self):
        pair = self.pair()
        initial_sends = len(self.paseo.steps("send_agent_prompt"))
        finding = self.batch_body(self.S0, self.entries(self.IDS, "Defect"), newline="\r\n")
        evidence = self.batch_body(self.S1, self.entries(self.IDS, "Fixed and tested"))
        complete = self.batch_body(self.S1, self.entries(self.IDS, "Verified on integrated tree"))

        sent_f = self.send_batch(pair, self.reviewer, "finding", "bf-1", finding)
        self.assertEqual((sent_f["action"], sent_f["to"], sent_f["mode"], sent_f["round"]),
                         ("sent", "implementer", "batch", 1))
        self.assertEqual(self.send_batch(pair, self.reviewer, "finding", "bf-1", finding)["action"],
                         "already-sent")
        impl_prompt = self.paseo.steps("send_agent_prompt")[-1]["prompt"]
        self.assertIn("review-batch-v1", impl_prompt)
        self.assertIn("omit --issue", impl_prompt)
        self.assertIn("Replace REQUEST_ID with a new unique token for each message", impl_prompt)
        self.assertIn("reuse it only when retrying the identical request", impl_prompt)
        self.assertIn("must not revert to any prior finding snapshot", impl_prompt)
        self.assertIn(self.S0, impl_prompt)
        self.assertNotIn("--kind resolved", impl_prompt)
        self.assertTrue(impl_prompt.endswith(finding))

        sent_e = self.send_batch(pair, self.implementer, "evidence", "be-1", evidence, extra=("--queue",))
        self.assertEqual((sent_e["action"], sent_e["to"], sent_e["behavior"]), ("sent", "reviewer", "queue"))
        self.assertEqual(
            self.send_batch(pair, self.implementer, "evidence", "be-1", evidence, extra=("--queue",))["action"],
            "already-sent",
        )
        rev_prompt = self.paseo.steps("send_agent_prompt")[-1]["prompt"]
        self.assertIn("review-batch-v1", rev_prompt)
        self.assertIn("Replace REQUEST_ID with a new unique token for each message", rev_prompt)
        self.assertIn("reuse it only when retrying the identical request", rev_prompt)
        self.assertIn(self.S1, rev_prompt)
        self.assertIn("R1, R2, R3, R4, R5, R6, R7, G1", rev_prompt)
        self.assertIn("--kind complete", rev_prompt)
        self.assertIn("--kind finding", rev_prompt)
        self.assertIn('"resolved"', rev_prompt)

        sent_c = self.send_batch(pair, self.reviewer, "complete", "bc-1", complete)
        self.assertEqual((sent_c["action"], sent_c["to"], sent_c["snapshot"]), ("sent", "root", self.S1))
        self.assertEqual(self.send_batch(pair, self.reviewer, "complete", "bc-1", complete)["action"],
                         "already-sent")

        collab_sends = self.paseo.steps("send_agent_prompt")[initial_sends:]
        self.assertEqual(len(collab_sends), 3)
        self.assertEqual([step["agentId"] for step in collab_sends],
                         [self.implementer, self.reviewer, self.root])
        self.assertEqual(sum(step["agentId"] == self.root for step in collab_sends), 1)

        status = self.call("status", self.root, "--pair", pair)
        self.assertEqual(status["state"], "completed")
        self.assertEqual(status["mode"], "batch")
        self.assertEqual(status["batch"]["phase"], "completed")
        self.assertEqual(status["batch"]["acceptedSnapshot"], self.S1)
        self.assertEqual(status["batch"]["pendingIds"], [])
        self.assertEqual(
            status["issues"],
            {item_id: {"state": "resolved", "round": 1} for item_id in self.IDS},
        )
        self.assertEqual([event["kind"] for event in status["events"]], ["finding", "evidence", "complete"])
        self.assertEqual([event["issues"] for event in status["events"]], [list(self.IDS)] * 3)
        self.assertNotIn("private-raw-sentinel", json.dumps(status))
        self.assertNotIn("fingerprint", json.dumps(status))
        path, _ = self.journal()
        self.assertNotIn("private-raw-sentinel", path.read_text(encoding="utf-8"))

    def test_strict_validation_rejects_malformed_duplicate_blank_and_oversized(self):
        pair = self.pair()
        initial_sends = len(self.paseo.steps("send_agent_prompt"))
        valid_item = '{"id":"R1","text":"Fix validation"}'
        bad_bodies = [
            f"review-batch-v1",
            f"review-batch-v1\n",
            f"\nreview-batch-v1\n{{\"snapshot\":\"{self.S0}\",\"items\":[{valid_item}]}}",
            f"review-batch-v1 \n{{\"snapshot\":\"{self.S0}\",\"items\":[{valid_item}]}}",
            f"review-batch-v1\n[]",
            f"review-batch-v1\n{{\"snapshot\":\"{self.S0}\",\"items\":[{valid_item}]}} trailing",
            f"review-batch-v1\n{{\"snapshot\":\"{self.S0}\",\"snapshot\":\"{self.S0}\",\"items\":[{valid_item}]}}",
            f"review-batch-v1\n{{\"snapshot\":\"{self.S0}\",\"\\u0073napshot\":\"{self.S0}\",\"items\":[{valid_item}]}}",
            f"review-batch-v1\n{{\"snapshot\":\"{self.S0}\",\"items\":[{{\"id\":\"R1\",\"text\":\"a\",\"text\":\"b\"}}]}}",
            f"review-batch-v1\n{{\"snapshot\":\"{self.S0}\",\"items\":[{valid_item}],\"extra\":NaN}}",
            f"review-batch-v1\n{{\"snapshot\":\"{self.S0}\",\"items\":[{valid_item}],\"extra\":Infinity}}",
            f"review-batch-v1\n{{\"snapshot\":\"{self.S0}\",\"items\":[{valid_item}],\"extra\":1}}",
            f"review-batch-v1\n{{\"snapshot\":\"{self.S0}\",\"items\":[{{\"id\":\"R1\",\"text\":\"a\",\"x\":1}}]}}",
            f"review-batch-v1\n{{\"snapshot\":\"{self.S0}\",\"items\":[{{\"id\":\"R1\"}}]}}",
            f"review-batch-v1\n{{\"snapshot\":\"{self.S0}\",\"items\":[]}}",
            f"review-batch-v1\n{{\"snapshot\":\"{self.S0}\",\"items\":[{{\"id\":\"R1\",\"text\":\"   \"}}]}}",
            f"review-batch-v1\n{{\"snapshot\":\"{self.S0}\",\"items\":[{{\"id\":\"R1\",\"text\":\"a\\u0000b\"}}]}}",
            f"review-batch-v1\n{{\"snapshot\":\"{self.S0}\",\"items\":[{{\"id\":\"R 1\",\"text\":\"a\"}}]}}",
            f"review-batch-v1\n{{\"snapshot\":\"{self.S0}\",\"items\":[{{\"id\":\"{'a' * 129}\",\"text\":\"a\"}}]}}",
            f"review-batch-v1\n{{\"snapshot\":\"{self.S0}\",\"items\":[{{\"id\":1,\"text\":\"a\"}}]}}",
            f"review-batch-v1\n{{\"snapshot\":\"{'A' * 40}\",\"items\":[{valid_item}]}}",
            f"review-batch-v1\n{{\"snapshot\":\"{'0' * 39}\",\"items\":[{valid_item}]}}",
            f"review-batch-v1\n{{\"snapshot\":\"{'0' * 41}\",\"items\":[{valid_item}]}}",
            f"review-batch-v1\n{{\"snapshot\":\"{'0' * 63}\",\"items\":[{valid_item}]}}",
            f"review-batch-v1\n{{\"snapshot\":\"{'0' * 65}\",\"items\":[{valid_item}]}}",
            f"review-batch-v1\n{{\"snapshot\":\"{'g' * 40}\",\"items\":[{valid_item}]}}",
            self.batch_body(self.S0, [{"id": "R1", "text": "a"}, {"id": "R1", "text": "b"}]),
            self.batch_body(self.S0, self.entries(["R1"]), resolved=[]),
            self.batch_body(self.S0, self.entries(["R1"]), resolved=self.entries(["R2"])),
            self.batch_body(self.S0, [{"id": "R1", "text": "x" * 4001}]),
            self.batch_body(self.S0, self.entries([f"I{i}" for i in range(65)])),
            self.batch_body(self.S0, [{"id": f"I{i}", "text": "x" * 1100} for i in range(64)]),
        ]
        for idx, bad in enumerate(bad_bodies):
            with self.subTest(idx=idx):
                self.send_batch(pair, self.reviewer, "finding", f"bad-{idx}", bad, ok=False)
        self.assertEqual(len(self.paseo.steps("send_agent_prompt")), initial_sends)
        status = self.call("status", self.root, "--pair", pair)
        self.assertEqual(status["issues"], {})
        self.assertEqual(status["events"], [])
        self.assertNotIn("mode", status)

    def test_roles_snapshots_replay_and_protocol_switching_are_enforced(self):
        pair = self.pair()
        initial_sends = len(self.paseo.steps("send_agent_prompt"))
        finding = self.batch_body(self.S0, self.entries(self.IDS))
        self.send_batch(pair, self.implementer, "finding", "wrong-1", finding, ok=False)
        self.send_batch(pair, self.root, "finding", "wrong-2", finding, ok=False)
        self.send_batch(pair, self.implementer, "evidence", "early-e", finding, ok=False)
        self.send_batch(pair, self.reviewer, "complete", "early-c", finding, ok=False)
        self.send_batch(pair, self.reviewer, "finding", "with-issue", finding, issue="R1", ok=False)
        self.send_batch(pair, self.reviewer, "resolved", "res-batch", finding, issue="R1", ok=False)
        self.assertEqual(len(self.paseo.steps("send_agent_prompt")), initial_sends)

        self.send_batch(pair, self.reviewer, "finding", "bf-1", finding)
        # Mismatched replay on same request ID fails closed.
        self.send_batch(pair, self.reviewer, "finding", "bf-1",
                        self.batch_body(self.S0, self.entries(["R1"])), ok=False)
        self.send_batch(pair, self.reviewer, "finding", "bf-1", finding, extra=("--queue",), ok=False)
        # Protocol switching and single-issue bypasses blocked.
        self.send_batch(pair, self.reviewer, "complete", "plain-c", "All done\n", ok=False)
        self.send_batch(pair, self.implementer, "evidence", "single-e", "Fixed\n", issue="R1", ok=False)
        self.send_batch(pair, self.reviewer, "resolved", "single-r", "Done\n", issue="R1", ok=False)
        self.send_batch(pair, self.reviewer, "resolved", "no-issue-r", "Done\n", ok=False)
        # Wrong role, stale snapshot, missing G1, extra G2, resolved field on evidence.
        self.send_batch(pair, self.reviewer, "evidence", "wrong-e",
                        self.batch_body(self.S1, self.entries(self.IDS)), ok=False)
        self.send_batch(pair, self.implementer, "evidence", "stale-e", finding, ok=False)
        self.send_batch(pair, self.implementer, "evidence", "missing-g1",
                        self.batch_body(self.S1, self.entries(self.IDS[:-1])), ok=False)
        self.send_batch(pair, self.implementer, "evidence", "extra-g2",
                        self.batch_body(self.S1, self.entries((*self.IDS, "G2"))), ok=False)
        self.send_batch(pair, self.implementer, "evidence", "res-on-e",
                        self.batch_body(self.S1, self.entries(["R1"]), resolved=self.entries(self.IDS[1:])),
                        ok=False)
        self.send_batch(pair, self.implementer, "evidence", "be-1",
                        self.batch_body(self.S1, self.entries(self.IDS)))
        # Complete / correction checks.
        self.send_batch(pair, self.implementer, "complete", "wrong-c",
                        self.batch_body(self.S1, self.entries(self.IDS)), ok=False)
        self.send_batch(pair, self.reviewer, "complete", "plain-c-2", "Summary\n", ok=False)
        self.send_batch(pair, self.reviewer, "complete", "stale-c", finding, ok=False)
        self.send_batch(pair, self.reviewer, "complete", "unrev-c",
                        self.batch_body(self.S2, self.entries(self.IDS)), ok=False)
        self.send_batch(pair, self.reviewer, "complete", "missing-g1-c",
                        self.batch_body(self.S1, self.entries(self.IDS[:-1])), ok=False)
        self.send_batch(pair, self.reviewer, "complete", "res-on-c",
                        self.batch_body(self.S1, self.entries(["R1"]), resolved=self.entries(self.IDS[1:])),
                        ok=False)
        self.assertEqual(len(self.paseo.steps("send_agent_prompt")), initial_sends + 2)

        # Legacy pair cannot switch to batch mode either.
        self.call("close", self.root, "--pair", pair)
        impl2 = self.dispatch("implementation-agent", "impl-legacy")["agent"]
        rev2 = self.dispatch("diff-review-agent", "rev-legacy", "--frame", "legacy-v1")["agent"]
        legacy = self.call(
            "pair", self.root, "--task", "impl-legacy", "--review-task", "rev-legacy", "--frame", "legacy-v1",
            "--implementer", impl2, "--reviewer", rev2,
        )["pairId"]
        self.send_batch(legacy, rev2, "finding", "lf-1", "Issue\n", issue="L1")
        # Simulate pre-existing legacy journal entry without explicit mode field.
        self.change_state(lambda state: state["collabPairs"][legacy].pop("mode"))
        self.send_batch(legacy, rev2, "complete", "switch-batch",
                        self.batch_body(self.S0, self.entries(["L1"])), ok=False)
        self.send_batch(legacy, impl2, "evidence", "le-1", "Fixed\n", issue="L1")
        self.send_batch(legacy, rev2, "resolved", "lr-1", "Resolved\n", issue="L1")
        self.send_batch(legacy, rev2, "complete", "lc-1", "All legacy done\n")

    def test_round_two_partial_correction_integrated_complete_and_cap(self):
        pair = self.pair()
        initial_sends = len(self.paseo.steps("send_agent_prompt"))
        self.send_batch(pair, self.reviewer, "finding", "f1", self.batch_body(self.S0, self.entries(self.IDS)))
        self.send_batch(pair, self.implementer, "evidence", "e1", self.batch_body(self.S1, self.entries(self.IDS)))
        # Partial correction, overlap, duplicate resolved, stale snapshot, and new defect rejected.
        self.send_batch(pair, self.reviewer, "finding", "partial",
                        self.batch_body(self.S1, self.entries(["G1"])), ok=False)
        self.send_batch(pair, self.reviewer, "finding", "overlap",
                        self.batch_body(self.S1, self.entries(["G1"]), resolved=self.entries(self.IDS)), ok=False)
        self.send_batch(pair, self.reviewer, "finding", "dup-res",
                        self.batch_body(self.S1, self.entries(["G1"]),
                                        resolved=self.entries([*self.IDS[:-1], "R1"])), ok=False)
        self.send_batch(pair, self.reviewer, "finding", "stale-f2",
                        self.batch_body(self.S0, self.entries(["G1"]), resolved=self.entries(self.IDS[:-1])),
                        ok=False)
        self.send_batch(pair, self.reviewer, "finding", "new-defect",
                        self.batch_body(self.S1, self.entries(["G1", "G2"]),
                                        resolved=self.entries(self.IDS[:-1])), ok=False)
        # Valid round-2 correction sends one message to implementer, zero resolved wakes.
        f2 = self.send_batch(
            pair, self.reviewer, "finding", "f2",
            self.batch_body(self.S1, self.entries(["G1"], "Still failing"),
                            resolved=self.entries(self.IDS[:-1], "Verified fixed")),
        )
        self.assertEqual((f2["to"], f2["round"], f2["issues"], f2["resolvedIssues"]),
                         ("implementer", 2, ["G1"], list(self.IDS[:-1])))
        f2_prompt = self.paseo.steps("send_agent_prompt")[-1]["prompt"]
        self.assertIn("Replace REQUEST_ID with a new unique token for each message", f2_prompt)
        self.assertIn("reuse it only when retrying the identical request", f2_prompt)
        self.assertIn("must not revert to any prior finding snapshot", f2_prompt)
        self.assertIn(f"{self.S0}, {self.S1}", f2_prompt)
        status = self.call("status", self.root, "--pair", pair)
        self.assertEqual(status["batch"]["pendingIds"], ["G1"])
        self.assertEqual(status["issues"]["R1"], {"state": "resolved", "round": 1})
        self.assertEqual(status["issues"]["G1"], {"state": "awaiting-evidence", "round": 2})
        # Reverted S0, unchanged S1, and already-resolved R1 are rejected in round 2.
        self.send_batch(pair, self.implementer, "evidence", "revert-s0",
                        self.batch_body(self.S0, self.entries(["G1"])), ok=False)
        self.send_batch(pair, self.implementer, "evidence", "same-s1",
                        self.batch_body(self.S1, self.entries(["G1"])), ok=False)
        self.send_batch(pair, self.implementer, "evidence", "reopen-r1",
                        self.batch_body(self.S2, self.entries(["R1", "G1"])), ok=False)
        self.send_batch(pair, self.implementer, "evidence", "e2",
                        self.batch_body(self.S2, self.entries(["G1"])))
        # Round-2 complete must cover all 8 IDs including previously resolved R1..R7 on S2.
        self.send_batch(pair, self.reviewer, "complete", "missing-prev",
                        self.batch_body(self.S2, self.entries(["G1"])), ok=False)
        self.send_batch(pair, self.reviewer, "complete", "stale-s1",
                        self.batch_body(self.S1, self.entries(self.IDS)), ok=False)
        done = self.send_batch(pair, self.reviewer, "complete", "c2",
                               self.batch_body(self.S2, self.entries(self.IDS, "Rechecked tree")))
        self.assertEqual((done["to"], done["snapshot"]), ("root", self.S2))
        self.assertEqual(len(self.paseo.steps("send_agent_prompt")) - initial_sends, 5)
        final = self.call("status", self.root, "--pair", pair)
        self.assertEqual(final["issues"]["R1"], {"state": "resolved", "round": 1})
        self.assertEqual(final["issues"]["G1"], {"state": "resolved", "round": 2})
        self.assertEqual(final["batch"]["acceptedSnapshot"], self.S2)
        # Formal delta succeeds after batch completion.
        delta = self.dispatch("diff-review-agent", "review", "--frame", "batch-v1", "--delta", "1")
        self.assertEqual(delta["agent"], self.reviewer)

        # Two-round cap escalates to Main and keeps round-2 issues un-closed.
        impl2 = self.dispatch("implementation-agent", "impl-cap")["agent"]
        rev2 = self.dispatch("diff-review-agent", "rev-cap", "--frame", "cap-v1")["agent"]
        cap_pair = self.call(
            "pair", self.root, "--task", "impl-cap", "--review-task", "rev-cap", "--frame", "cap-v1",
            "--implementer", impl2, "--reviewer", rev2,
        )["pairId"]
        self.send_batch(cap_pair, rev2, "finding", "cf1", self.batch_body(self.S0, self.entries(["A1", "A2"])))
        self.send_batch(cap_pair, impl2, "evidence", "ce1", self.batch_body(self.S1, self.entries(["A1", "A2"])))
        self.send_batch(cap_pair, rev2, "finding", "cf2", self.batch_body(self.S1, self.entries(["A1", "A2"])))
        self.send_batch(cap_pair, impl2, "evidence", "ce2", self.batch_body(self.S2, self.entries(["A1", "A2"])))
        escalated = self.send_batch(
            cap_pair, rev2, "finding", "cf3",
            self.batch_body(self.S2, self.entries(["A1"]), resolved=self.entries(["A2"])),
        )
        self.assertEqual((escalated["kind"], escalated["to"], escalated["round"]), ("escalate", "root", 2))
        self.assertEqual(self.paseo.steps("send_agent_prompt")[-1]["agentId"], self.root)
        self.assertIn("reached two fix rounds", self.paseo.steps("send_agent_prompt")[-1]["prompt"])
        cap_status = self.call("status", self.root, "--pair", cap_pair)
        self.assertEqual((cap_status["state"], cap_status["batch"]["phase"]), ("escalated", "escalated"))
        self.assertEqual(cap_status["issues"]["A1"], {"state": "awaiting-review", "round": 2})
        self.assertEqual(cap_status["issues"]["A2"], {"state": "awaiting-review", "round": 2})
        self.send_batch(cap_pair, rev2, "complete", "after-cap",
                        self.batch_body(self.S2, self.entries(["A1", "A2"])), ok=False)
        # Formal delta succeeds after escalation.
        self.assertEqual(
            self.dispatch("diff-review-agent", "rev-cap", "--frame", "cap-v1", "--delta", "1")["agent"], rev2,
        )

    def test_ordinary_escalation_and_uncertain_delivery_fail_closed(self):
        pair = self.pair()
        self.send_batch(pair, self.reviewer, "finding", "f1", self.batch_body(self.S0, self.entries(["R1"])))
        # Ordinary escalation with opaque body (even starting with batch marker) stays available.
        esc = self.send_batch(pair, self.implementer, "escalate", "esc-1",
                              "review-batch-v1\nDisagreement about requirement\n", issue="R1")
        self.assertEqual((esc["kind"], esc["to"]), ("escalate", "root"))
        status = self.call("status", self.root, "--pair", pair)
        self.assertEqual((status["state"], status["batch"]["phase"]), ("escalated", "escalated"))
        self.send_batch(pair, self.reviewer, "evidence", "after-esc",
                        self.batch_body(self.S1, self.entries(["R1"])), ok=False)

        impl2 = self.dispatch("implementation-agent", "impl-unc")["agent"]
        rev2 = self.dispatch("diff-review-agent", "rev-unc", "--frame", "unc-v1")["agent"]
        unc_pair = self.call(
            "pair", self.root, "--task", "impl-unc", "--review-task", "rev-unc", "--frame", "unc-v1",
            "--implementer", impl2, "--reviewer", rev2,
        )["pairId"]
        sends = []

        def fail(tool, **args):
            if tool == "send_agent_prompt":
                sends.append(args)
                raise RuntimeError("transport failure")
            return self.paseo(tool, **args)

        self.transport = fail
        finding = self.batch_body(self.S0, self.entries(self.IDS))
        err = self.send_batch(unc_pair, rev2, "finding", "u1", finding, ok=False)
        self.assertIn("delivery uncertain", err["reason"])
        self.send_batch(unc_pair, rev2, "finding", "u1", finding, ok=False)
        self.send_batch(unc_pair, rev2, "finding", "u2", finding, ok=False)
        self.assertEqual(len(sends), 1)
        unc_status = self.call("status", self.root, "--pair", unc_pair)
        self.assertEqual(unc_status["events"][0]["deliveryStatus"], "uncertain")
        self.assertEqual(unc_status["issues"], {})
        self.assertNotIn("mode", unc_status)
        self.assertNotIn("batch", unc_status)

    def test_active_pair_blocks_redundant_root_dispatch_and_preserves_reconciliation(self):
        pair = self.pair()
        updated = self.directory / "updated"
        updated.write_text("Project｜Follow-up change\n\nNew instructions.", encoding="utf-8")
        before = len(self.paseo.steps("send_agent_prompt"))
        # Preview, queued, normal, delta, new frame, and quota-failed on both tasks blocked.
        for args in (
            ("diff-review-agent", "review", "--frame", "batch-v1", "--delta", "1", "--prepare-notify"),
            ("diff-review-agent", "review", "--frame", "batch-v1", "--delta", "1", "--dry-run"),
            ("diff-review-agent", "review", "--frame", "batch-v1", "--delta", "1", "--behavior", "queue"),
            ("diff-review-agent", "review", "--frame", "batch-v1", "--delta", "1", "--await-notify"),
            ("diff-review-agent", "review", "--frame", "batch-v1", "--delta", "1", "--quota-failed", "Reviewer"),
            ("implementation-agent", "implementation", "--prepare-notify"),
            ("implementation-agent", "implementation", "--behavior", "queue"),
            ("implementation-agent", "implementation", "--await-notify"),
        ):
            with self.subTest(args=args):
                res = self.dispatch(args[0], args[1], *args[2:], prompt=updated, ok=False)
                self.assertIn("active collaboration", res["reason"])
        self.assertEqual(len(self.paseo.steps("send_agent_prompt")), before)

        # Changed identity check still fires before active-pair guard.
        with patch.dict(os.environ, {"PASEO_AGENT_ID": self.other}):
            mismatch = self.dispatch("diff-review-agent", "review", "--frame", "batch-v1", "--delta", "1",
                                     prompt=updated, ok=False)
            self.assertIn("conflicts with PASEO_AGENT_ID", mismatch["reason"])

        # Exact replay of original completed dispatch stays idempotent.
        self.assertEqual(
            self.dispatch("diff-review-agent", "review", "--frame", "batch-v1")["action"], "already-sent",
        )
        # Unrelated task, other workspace, and same reviewer task in a different frame remain allowed.
        self.assertEqual(self.dispatch("implementation-agent", "unrelated", prompt=updated)["action"], "create")
        other_frame = self.dispatch("diff-review-agent", "review", "--frame", "other-frame", prompt=updated)
        self.assertEqual(other_frame["action"], "create")
        self.assertNotEqual(other_frame["agent"], self.reviewer)
        self.assertEqual(self.call("status", self.reviewer)["pairId"], pair)
        still_blocked = self.dispatch("diff-review-agent", "review", "--frame", "batch-v1",
                                      "--delta", "1", prompt=updated, ok=False)
        self.assertIn("active collaboration", still_blocked["reason"])
        self.paseo.agents[self.root]["workspaceId"] = "other-ws"
        self.assertEqual(
            self.dispatch("diff-review-agent", "review", "--frame", "batch-v1",
                          workspace="other-ws", prompt=updated)["action"], "create",
        )
        self.paseo.agents[self.root]["workspaceId"] = "work"

        # Active pair stored in explicit default home alias also blocks root dispatch.
        default_home = str(Path.home() / ".paseo")
        primary, state = self.journal()
        explicit = primary.with_name(f"{router.digest(None, default_home)}.json")
        pair_entry = state["collabPairs"].pop(pair)
        primary.write_text(json.dumps(state), encoding="utf-8")
        explicit.write_text(json.dumps({
            "journalHome": state["journalHome"],
            "collabPairs": {pair: pair_entry},
        }), encoding="utf-8")
        cross_err = self.dispatch("diff-review-agent", "review", "--frame", "batch-v1", "--delta", "1",
                                  prompt=updated, ok=False)
        self.assertIn("active collaboration", cross_err["reason"])
        explicit.unlink()
        state["collabPairs"][pair] = pair_entry
        primary.write_text(json.dumps(state), encoding="utf-8")

        # --confirmed-not-sent without pending checkpoint is still rejected with exact reason.
        no_pending = self.dispatch("diff-review-agent", "review", "--frame", "batch-v1", "--delta", "1",
                                   "--confirmed-not-sent", prompt=updated, ok=False)
        self.assertEqual(no_pending["reason"], "reconciliation requires the same pending attempt")

        # Subscription cancellation (distinct from recovery/reconciliation) preserves identity checks.
        review_key = router.digest("work", "review")
        reviewer_scope = self.paseo.agents[self.reviewer]["labels"][router.SCOPE]
        req = router.digest(reviewer_scope, 1, updated.read_text(encoding="utf-8"), None, None)
        pending = {
            "stage": "subscribe", "owner": self.root, "workspace": "work",
            "attempt": req, "request": req, "retired": [], "activeTurnBehavior": "queue",
            "choice": {"action": "reuse", "profile": "Reviewer", "agent": self.reviewer},
        }
        self.change_state(lambda s: s["tasks"][review_key].update(pending=dict(pending)))
        with patch.dict(os.environ, {"PASEO_AGENT_ID": self.other}):
            bad_cancel = self.entry(
                "recover", "diff-review-agent", "--workspace", "work", "--session", self.root,
                "--task", "review", "--frame", "batch-v1", "--delta", "1",
                "--prompt-file", str(updated), "--cancel-subscription", self.reviewer,
            )
        self.assertFalse(bad_cancel["ok"])
        self.assertIn("conflicts with PASEO_AGENT_ID", bad_cancel["reason"])
        cancel = self.entry(
            "recover", "diff-review-agent", "--workspace", "work", "--session", self.root,
            "--task", "review", "--frame", "batch-v1", "--delta", "1",
            "--prompt-file", str(updated), "--cancel-subscription", self.reviewer,
        )
        self.assertEqual((cancel["ok"], cancel["action"]), (True, "cancelled"))

        # Genuine pending subscribe recovery is not blocked, while identity/behavior checks remain strict.
        self.change_state(lambda s: s["tasks"][review_key].update(pending=dict(pending)))
        with patch.dict(os.environ, {"PASEO_AGENT_ID": self.other}):
            bad_recover = self.entry(
                "recover", "diff-review-agent", "--workspace", "work", "--session", self.root,
                "--task", "review", "--frame", "batch-v1", "--delta", "1",
                "--prompt-file", str(updated),
            )
        self.assertFalse(bad_recover["ok"])
        self.assertIn("conflicts with PASEO_AGENT_ID", bad_recover["reason"])
        wrong_behavior = self.entry(
            "recover", "diff-review-agent", "--workspace", "work", "--session", self.root,
            "--task", "review", "--frame", "batch-v1", "--delta", "1",
            "--behavior", "steer", "--prompt-file", str(updated),
        )
        self.assertFalse(wrong_behavior["ok"])
        self.assertIn("original --behavior", wrong_behavior["reason"])
        resumed = self.entry(
            "recover", "diff-review-agent", "--workspace", "work", "--session", self.root,
            "--task", "review", "--frame", "batch-v1", "--delta", "1",
            "--prompt-file", str(updated),
        )
        self.assertEqual((resumed["ok"], resumed["action"], resumed["sent"], resumed["agent"]),
                         (True, "subscribe", False, self.reviewer))

        # Genuine send reconciliation (--confirmed-not-sent) is not blocked, while safety checks fire.
        self.change_state(lambda s: s["tasks"][review_key].update(pending={**pending, "stage": "send"}))
        sends_before_reconcile = len(self.paseo.steps("send_agent_prompt"))
        with patch.dict(os.environ, {"PASEO_AGENT_ID": self.other}):
            bad_id = self.dispatch("diff-review-agent", "review", "--frame", "batch-v1", "--delta", "1",
                                   "--confirmed-not-sent", prompt=updated, ok=False)
            self.assertIn("conflicts with PASEO_AGENT_ID", bad_id["reason"])
        wrong_caller = self.dispatch("diff-review-agent", "review", "--frame", "batch-v1", "--delta", "1",
                                     "--confirmed-not-sent", sender=self.other, prompt=updated, ok=False)
        self.assertEqual(wrong_caller["reason"], "reconciliation requires the same pending attempt")
        wrong_prompt = self.dispatch("diff-review-agent", "review", "--frame", "batch-v1", "--delta", "1",
                                     "--confirmed-not-sent", prompt=self.brief, ok=False)
        self.assertEqual(wrong_prompt["reason"], "reconciliation requires the same pending attempt")
        wrong_mode = self.dispatch("diff-review-agent", "review", "--frame", "batch-v1", "--delta", "1",
                                   "--confirmed-not-sent", "--behavior", "steer", prompt=updated, ok=False)
        self.assertIn("original --behavior", wrong_mode["reason"])
        self.assertEqual(len(self.paseo.steps("send_agent_prompt")), sends_before_reconcile)
        reconciled = self.dispatch("diff-review-agent", "review", "--frame", "batch-v1", "--delta", "1",
                                   "--confirmed-not-sent", "--behavior", "queue", prompt=updated)
        self.assertEqual((reconciled["action"], reconciled["agent"]), ("reuse", self.reviewer))
        self.assertEqual(len(self.paseo.steps("send_agent_prompt")), sends_before_reconcile + 1)
        _, after_state = self.journal()
        self.assertNotIn("pending", after_state["tasks"][review_key])
        superseded = self.call("status", self.reviewer, ok=False)
        self.assertEqual(superseded["reason"], "participant dispatch changed after pairing")

        # After closing the pair, formal delta dispatch succeeds.
        self.call("close", self.root, "--pair", pair)
        delta = self.dispatch("diff-review-agent", "review", "--frame", "batch-v1", "--delta", "2",
                              prompt=updated)
        self.assertEqual(delta["agent"], self.reviewer)
