"""Deterministic concurrency tests exercising real router.entry() and flock."""

import copy
import fcntl
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from paseo_flow import cli, router


class ConcurrentPaseo:
    def __init__(self):
        self._lock = threading.Lock()
        self.calls = []
        self.profiles = {}
        self.usage = {}
        self.agents = {}
        self.subscribed = set()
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

    def steps(self, name):
        with self._lock:
            return [args for tool, args in self.calls if tool == name]

    def __call__(self, tool, **args):
        with self._lock:
            self.calls.append((tool, copy.deepcopy(args)))
        if self.hook is not None:
            override = self.hook(tool, args)
            if override is not None:
                return override
        if tool == "list_profiles":
            with self._lock:
                return dict(
                    profiles=copy.deepcopy(list(self.profiles.values())),
                    usage=copy.deepcopy(self.usage),
                )
        if tool == "list_agents":
            with self._lock:
                rows = list(self.agents.values())
                ws = args.get("workspaceId")
                if ws is not None:
                    rows = [r for r in rows if r.get("workspaceId") == ws]
                return {"agents": copy.deepcopy(rows)}
        if tool == "get_agent_status":
            with self._lock:
                agent = self.agents[args["agentId"]]
                return dict(
                    status=agent["status"],
                    snapshot=dict(
                        id=agent["agentId"],
                        provider=agent.get("provider"),
                        model=agent.get("model"),
                        parentAgentId=agent.get("parentAgentId"),
                        archived=bool(agent.get("archivedAt")),
                    ),
                )
        if tool == "is_subscribed":
            with self._lock:
                return (args["caller"], args["agent"]) in self.subscribed
        if tool == "create_agent":
            aid = str(uuid4())
            provider, model = args["provider"].split("/", 1)
            with self._lock:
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
            return {
                "agentId": aid,
                "workspaceId": args["workspaceId"],
                "parentAgentId": args.get("callerAgentId"),
            }
        if tool == "send_agent_prompt":
            return {"success": True, "deliveryStatus": "queued"}
        if tool == "subscriptions":
            return []
        if tool == "profile_settings":
            with self._lock:
                return copy.deepcopy(list(self.profiles.values()))
        raise AssertionError(tool)


class NestedConcurrencyTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.dir = Path(folder.name)
        self.cache = self.dir / "cache"
        self.prompt = self.dir / "prompt.md"
        self.prompt.write_text("Parent brief", encoding="utf-8")
        self.sub_prompt = self.dir / "sub.md"
        self.sub_prompt.write_text("Subtask brief", encoding="utf-8")
        self.config = self.dir / "config.json"
        (self.dir / "Explore.md").write_text("---\nmodel: ignored\n---\nExplore body\n", encoding="utf-8")
        self.paseo = ConcurrentPaseo()
        self.paseo.add("Reader", "pi", "vendor/reader-a")
        self.paseo.add("Fallback Reader", "pi", "vendor/reader-b")
        self.paseo.add("Implementer", "antigravity", "gemini-example-impl", modeId="full-access")
        self.paseo.add("Small Implementer", "pi", "vendor/small-1", modeId="full-access")
        self.root = "00000000-0000-4000-8000-000000000001"
        self.paseo.agents[self.root] = dict(
            agentId=self.root,
            workspaceId="ws",
            status="idle",
            labels={},
            provider="antigravity",
            model="gemini-example-impl",
        )
        for swap in (
            patch.object(router, "CONFIG_DIR", self.dir),
            patch.object(router, "ROLE_DIR", self.dir),
            patch.object(router, "PASEO_CONFIG", self.config),
            patch("paseo_flow.paseo_transport.call", self.paseo),
            patch.dict(os.environ, {}, clear=True),
        ):
            swap.start()
            self.addCleanup(swap.stop)

    def journal_path(self):
        return self.cache / "routing" / f"{router.digest(None, None)}.json"

    def lock_path(self):
        return self.cache / "routing" / f"{router.digest(None, None)}.lock"

    def load_journal(self):
        return json.loads(self.journal_path().read_text(encoding="utf-8"))

    def run_entry(self, argv):
        args = cli.parser().parse_args(argv)
        return router.entry(args, self.cache, cli.private_directory)

    def make_impl(self, task):
        out, code = self.run_entry(
            [
                "dispatch",
                "implementer",
                "--session",
                self.root,
                "--workspace",
                "ws",
                "--task",
                task,
                "--prompt-file",
                str(self.prompt),
            ]
        )
        self.assertEqual(code, 0, out)
        impl = out["agent"]
        return impl, router.subtask_prefix("ws", task, impl)

    def test_routing_files_are_private_under_permissive_umask(self):
        tests_dir = Path(__file__).resolve().parent
        script = """
import unittest
from test_concurrency import NestedConcurrencyTests

case = NestedConcurrencyTests("check_routing_file_modes")
result = unittest.TextTestRunner().run(case)
raise SystemExit(not result.wasSuccessful())
"""
        child = subprocess.run(
            [sys.executable, "-B", "-c", script], cwd=tests_dir.parent,
            env={**os.environ, "PYTHONPATH": str(tests_dir)}, umask=0,
            text=True, capture_output=True, timeout=15,
        )
        self.assertEqual(child.returncode, 0, child.stderr)

    def check_routing_file_modes(self):
        self.assertEqual(stat.S_IMODE(self.prompt.stat().st_mode), 0o666)
        temp_modes = set()
        fsync = os.fsync

        def record_temp_mode(fd):
            temp_modes.add(stat.S_IMODE(os.fstat(fd).st_mode))
            fsync(fd)

        with patch.object(os, "fsync", record_temp_mode):
            impl, prefix = self.make_impl("MODE")
            result, code = self.run_entry([
                "dispatch", "reader", "--session", impl, "--workspace", "ws", "--task", prefix + "modes",
                "--prompt-file", str(self.sub_prompt),
            ])
            self.assertEqual(code, 0, result)
        self.assertTrue(any((self.cache / "routing").glob("caller-*.lock")))
        self.assertTrue(any((self.cache / "routing").glob("task-*.lock")))
        with self.subTest("temporary journal before rename"):
            self.assertEqual(temp_modes, {0o600})
        with self.subTest("published journal"):
            self.assertEqual(stat.S_IMODE(self.journal_path().stat().st_mode), 0o600)
        with self.subTest("routing locks"):
            locks = (self.cache / "routing").glob("*.lock")
            self.assertEqual({stat.S_IMODE(lock.stat().st_mode) for lock in locks}, {0o600})

    def test_independent_implementers_overlap_and_preserve_all_receipts(self):
        i1, p1 = self.make_impl("TASK-1")
        i2, p2 = self.make_impl("TASK-2")
        create_barrier = threading.Barrier(2, timeout=3)
        send_barrier = threading.Barrier(2, timeout=3)

        def hook(tool, args):
            if tool == "create_agent":
                create_barrier.wait()
            elif tool == "send_agent_prompt":
                send_barrier.wait()
            return None

        self.paseo.hook = hook
        results = {}

        def worker(name, role, caller, task):
            results[name] = self.run_entry(
                [
                    "dispatch",
                    role,
                    "--session",
                    caller,
                    "--workspace",
                    "ws",
                    "--task",
                    task,
                    "--prompt-file",
                    str(self.sub_prompt),
                ]
            )

        t1 = threading.Thread(target=worker, args=("one", "reader", i1, f"{p1}r1"))
        t2 = threading.Thread(target=worker, args=("two", "Explore", i2, f"{p2}e1"))
        t1.start()
        t2.start()
        t1.join(5)
        t2.join(5)
        self.assertEqual(results["one"][1], 0, results["one"])
        self.assertEqual(results["two"][1], 0, results["two"])
        s1 = results["one"][0]["agent"]
        s2 = results["two"][0]["agent"]
        self.assertNotEqual(s1, s2)

        journal = self.load_journal()
        self.assertTrue({i1, i2, s1, s2}.issubset(set(journal["workers"])))
        self.assertIn(s1, journal["dispatchRecords"])
        self.assertIn(s2, journal["dispatchRecords"])
        self.assertEqual(journal["dispatchRecords"][s1]["depth"], 2)
        self.assertEqual(journal["dispatchRecords"][s2]["depth"], 2)
        self.assertIn(router.digest("ws", f"{p1}r1"), journal["tasks"])
        self.assertIn(router.digest("ws", f"{p2}e1"), journal["tasks"])
        self.assertIn(router.digest(i1, i1), journal["sessions"])
        self.assertIn(router.digest(i2, i2), journal["sessions"])
        self.assertNotIn("pending", journal["tasks"][router.digest("ws", f"{p1}r1")])
        self.assertNotIn("pending", journal["tasks"][router.digest("ws", f"{p2}e1")])

        send_barrier = threading.Barrier(2, timeout=3)
        followup = self.dir / "followup.md"
        followup.write_text("Follow-up brief", encoding="utf-8")
        reused = {}

        def reuse_worker(name, role, caller, task):
            reused[name] = self.run_entry(
                [
                    "dispatch",
                    role,
                    "--session",
                    caller,
                    "--workspace",
                    "ws",
                    "--task",
                    task,
                    "--prompt-file",
                    str(followup),
                ]
            )

        t1 = threading.Thread(target=reuse_worker, args=("one", "reader", i1, f"{p1}r1"))
        t2 = threading.Thread(target=reuse_worker, args=("two", "Explore", i2, f"{p2}e1"))
        t1.start()
        t2.start()
        t1.join(5)
        t2.join(5)
        self.assertEqual((reused["one"][0]["action"], reused["one"][0]["agent"]), ("reuse", s1))
        self.assertEqual((reused["two"][0]["action"], reused["two"][0]["agent"]), ("reuse", s2))

    def test_duplicate_concurrent_nested_dispatch_runs_once(self):
        impl, prefix = self.make_impl("TASK-DUP")
        entered = threading.Event()
        release = threading.Event()
        self.addCleanup(release.set)

        def hook(tool, args):
            if tool == "create_agent":
                entered.set()
                self.assertTrue(release.wait(3))
            return None

        self.paseo.hook = hook
        results = []

        def run():
            results.append(
                self.run_entry(
                    [
                        "dispatch",
                        "reader",
                        "--session",
                        impl,
                        "--workspace",
                        "ws",
                        "--task",
                        f"{prefix}same",
                        "--prompt-file",
                        str(self.sub_prompt),
                    ]
                )
            )

        t1 = threading.Thread(target=run)
        t2 = threading.Thread(target=run)
        t1.start()
        self.assertTrue(entered.wait(3))
        t2.start()
        time.sleep(0.1)
        self.assertTrue(t2.is_alive())
        self.assertEqual(
            len([a for a in self.paseo.steps("create_agent") if a["callerAgentId"] == impl]),
            1,
        )
        release.set()
        t1.join(5)
        t2.join(5)
        self.assertEqual([code for _, code in results], [0, 0], results)
        self.assertEqual(sorted(out["action"] for out, _ in results), ["already-sent", "create"])
        self.assertEqual(
            len([a for a in self.paseo.steps("create_agent") if a["callerAgentId"] == impl]),
            1,
        )
        self.assertEqual(
            len(
                [
                    a
                    for a in self.paseo.steps("send_agent_prompt")
                    if a["agentId"] == results[0][0]["agent"]
                ]
            ),
            1,
        )
        self.assertEqual(results[1][0]["agent"], results[0][0]["agent"])

    def test_concurrent_uncertain_failure_subscribe_and_recovery(self):
        i1, p1 = self.make_impl("TASK-FAIL")
        i2, p2 = self.make_impl("TASK-OK")
        send_barrier = threading.Barrier(2, timeout=3)
        fail_once = {"flag": True}

        def send_hook(tool, args):
            if tool == "send_agent_prompt":
                send_barrier.wait()
                agent = self.paseo.agents[args["agentId"]]
                if agent.get("parentAgentId") == i1 and fail_once["flag"]:
                    fail_once["flag"] = False
                    raise RuntimeError("upstream timeout")
            return None

        self.paseo.hook = send_hook
        out = {}

        def run(key, caller, task):
            out[key] = self.run_entry(
                [
                    "dispatch",
                    "reader",
                    "--session",
                    caller,
                    "--workspace",
                    "ws",
                    "--task",
                    task,
                    "--prompt-file",
                    str(self.sub_prompt),
                ]
            )

        t1 = threading.Thread(target=run, args=("fail", i1, f"{p1}r1"))
        t2 = threading.Thread(target=run, args=("ok", i2, f"{p2}r1"))
        t1.start()
        t2.start()
        t1.join(5)
        t2.join(5)
        self.assertEqual(out["fail"][1], 1, out["fail"])
        self.assertIn("outcome uncertain", out["fail"][0]["reason"])
        self.assertEqual(out["ok"][1], 0, out["ok"])
        sub2 = out["ok"][0]["agent"]
        journal = self.load_journal()
        t1_key = router.digest("ws", f"{p1}r1")
        self.assertEqual(journal["tasks"][t1_key]["pending"]["stage"], "send")
        sub1 = journal["tasks"][t1_key]["pending"]["choice"]["agent"]
        self.assertNotIn(sub1, journal["dispatchRecords"])
        self.assertEqual(journal["dispatchRecords"][sub2]["depth"], 2)
        self.assertNotIn("profiles", journal["sessions"].get(router.digest(i1, i1), {}))

        sub_barrier = threading.Barrier(2, timeout=3)

        def sub_hook(tool, args):
            if tool == "create_agent":
                sub_barrier.wait()
            return None

        self.paseo.hook = sub_hook
        sub_out = {}

        def run_await(key, caller, task):
            sub_out[key] = self.run_entry(
                [
                    "dispatch",
                    "Explore",
                    "--await-notify",
                    "--session",
                    caller,
                    "--workspace",
                    "ws",
                    "--task",
                    task,
                    "--prompt-file",
                    str(self.sub_prompt),
                ]
            )

        t1 = threading.Thread(target=run_await, args=("s1", i1, f"{p1}e1"))
        t2 = threading.Thread(target=run_await, args=("s2", i2, f"{p2}e1"))
        t1.start()
        t2.start()
        t1.join(5)
        t2.join(5)
        self.assertEqual(sub_out["s1"][0]["action"], "subscribe")
        self.assertEqual(sub_out["s2"][0]["action"], "subscribe")
        e1, e2 = sub_out["s1"][0]["agent"], sub_out["s2"][0]["agent"]
        journal = self.load_journal()
        self.assertEqual(
            journal["tasks"][router.digest("ws", f"{p1}e1")]["pending"]["stage"], "subscribe"
        )
        self.assertEqual(
            journal["tasks"][router.digest("ws", f"{p2}e1")]["pending"]["stage"], "subscribe"
        )
        self.assertEqual(journal["tasks"][t1_key]["pending"]["stage"], "send")

        self.paseo.subscribed.update({(i1, e1), (i2, e2)})
        rec_barrier = threading.Barrier(2, timeout=3)

        def rec_hook(tool, args):
            if tool == "send_agent_prompt":
                rec_barrier.wait()
            return None

        self.paseo.hook = rec_hook
        rec_out = {}

        def recover(key, caller, task):
            rec_out[key] = self.run_entry(
                [
                    "recover",
                    "Explore",
                    "--session",
                    caller,
                    "--workspace",
                    "ws",
                    "--task",
                    task,
                    "--prompt-file",
                    str(self.sub_prompt),
                ]
            )

        t1 = threading.Thread(target=recover, args=("e1", i1, f"{p1}e1"))
        t2 = threading.Thread(target=recover, args=("e2", i2, f"{p2}e1"))
        t1.start()
        t2.start()
        t1.join(5)
        t2.join(5)
        self.assertEqual((rec_out["e1"][1], rec_out["e2"][1]), (0, 0), rec_out)

        self.paseo.hook = None
        retry_out, retry_code = self.run_entry(
            [
                "dispatch",
                "reader",
                "--confirmed-not-sent",
                "--session",
                i1,
                "--workspace",
                "ws",
                "--task",
                f"{p1}r1",
                "--prompt-file",
                str(self.sub_prompt),
            ]
        )
        self.assertEqual(retry_code, 0, retry_out)
        self.assertEqual(retry_out["agent"], sub1)
        journal = self.load_journal()
        for aid in (sub1, sub2, e1, e2):
            self.assertEqual(journal["dispatchRecords"][aid]["depth"], 2)
            self.assertIn(aid, journal["workers"])

    def test_concurrent_quota_fallback_and_diagnostics_unblocked(self):
        i1, p1 = self.make_impl("TASK-Q1")
        i2, p2 = self.make_impl("TASK-Q2")
        self.paseo.profiles["Reader"]["usageReportIds"] = ["r-quota"]
        self.paseo.usage["r-quota"] = dict(
            status="available",
            stale=False,
            fetchedAt="1970-01-01T01:23:20Z",
            windows=[dict(id="w", usedPct=100, remainingPct=0)],
        )
        entered = threading.Event()
        release = threading.Event()

        def hook(tool, args):
            if tool == "create_agent" and args.get("callerAgentId") == i1:
                entered.set()
                self.assertTrue(release.wait(3))
            return None

        self.paseo.hook = hook
        out = {}

        def run_q(key, role, caller, task):
            out[key] = self.run_entry(
                [
                    "dispatch",
                    role,
                    "--session",
                    caller,
                    "--workspace",
                    "ws",
                    "--task",
                    task,
                    "--prompt-file",
                    str(self.sub_prompt),
                ]
            )

        t1 = threading.Thread(target=run_q, args=("q1", "reader", i1, f"{p1}r1"))
        t1.start()
        self.assertTrue(entered.wait(3))
        doc_out, doc_code = self.run_entry(
            ["doctor", "--session", self.root, "--workspace", "ws"]
        )
        self.assertEqual(doc_code, 0, doc_out)
        t2 = threading.Thread(target=run_q, args=("q2", "small-implementer", i2, f"{p2}s1"))
        t2.start()
        t2.join(3)
        self.assertFalse(t2.is_alive())
        self.assertEqual(out["q2"][1], 0, out["q2"])
        release.set()
        t1.join(3)
        self.assertEqual(out["q1"][1], 0, out["q1"])
        self.assertEqual(out["q1"][0]["profile"], "Fallback Reader")
        self.assertEqual(out["q2"][0]["profile"], "Small Implementer")
        journal = self.load_journal()
        self.assertEqual(journal["dispatchRecords"][out["q1"][0]["agent"]]["role"], "reader")
        self.assertEqual(
            journal["dispatchRecords"][out["q2"][0]["agent"]]["role"], "small-implementer"
        )

    def test_root_waits_for_shared_lock_and_stale_peek_cannot_run_as_root(self):
        i1, p1 = self.make_impl("TASK-EX")
        entered = threading.Event()
        release = threading.Event()
        root_done = threading.Event()

        def hook(tool, args):
            if tool == "create_agent" and args.get("callerAgentId") == i1:
                entered.set()
                self.assertTrue(release.wait(3))
            return None

        self.paseo.hook = hook
        results = {}

        def run_impl():
            results["impl"] = self.run_entry(
                [
                    "dispatch",
                    "reader",
                    "--session",
                    i1,
                    "--workspace",
                    "ws",
                    "--task",
                    f"{p1}r1",
                    "--prompt-file",
                    str(self.sub_prompt),
                ]
            )

        def run_root():
            results["root"] = self.run_entry(
                [
                    "dispatch",
                    "implementer",
                    "--session",
                    self.root,
                    "--workspace",
                    "ws",
                    "--task",
                    "TASK-ROOT2",
                    "--prompt-file",
                    str(self.prompt),
                ]
            )
            root_done.set()

        t_impl = threading.Thread(target=run_impl)
        t_impl.start()
        self.assertTrue(entered.wait(3))
        t_root = threading.Thread(target=run_root)
        t_root.start()
        time.sleep(0.1)
        self.assertFalse(root_done.is_set())
        release.set()
        t_impl.join(5)
        t_root.join(5)
        self.assertEqual(results["impl"][1], 0, results["impl"])
        self.assertEqual(results["root"][1], 0, results["root"])
        journal = self.load_journal()
        self.assertIn(results["impl"][0]["agent"], journal["dispatchRecords"])
        self.assertIn(results["root"][0]["agent"], journal["dispatchRecords"])

        i2, p2 = self.make_impl("TASK-STALE")
        orig_load = router.load_json
        wiped = {"done": False}
        stale_journal = self.journal_path()
        before_snapshot = self.load_journal()

        def wipe_after_peek(path, default):
            data = orig_load(path, default)
            if path == stale_journal and not wiped["done"]:
                wiped["done"] = True
                cleaned = copy.deepcopy(data)
                cleaned["dispatchRecords"].pop(i2, None)
                cleaned["workers"] = [w for w in cleaned["workers"] if w != i2]
                cleaned["tasks"].pop(router.digest("ws", "TASK-STALE"), None)
                stale_journal.write_text(json.dumps(cleaned), encoding="utf-8")
                self.paseo.agents[i2]["labels"] = {}
                self.paseo.agents[i2]["parentAgentId"] = None
            return data

        self.paseo.hook = None
        creates_before = len(self.paseo.steps("create_agent"))
        with patch.object(router, "load_json", side_effect=wipe_after_peek):
            stale_out, stale_code = self.run_entry(
                [
                    "dispatch",
                    "reader",
                    "--session",
                    i2,
                    "--workspace",
                    "ws",
                    "--task",
                    f"{p2}r1",
                    "--prompt-file",
                    str(self.sub_prompt),
                ]
            )
        self.assertEqual(stale_code, 1)
        self.assertIn(
            "nested shared dispatch requires a verified delegating caller",
            stale_out["reason"],
        )
        self.assertEqual(len(self.paseo.steps("create_agent")), creates_before)
        after_wipe = self.load_journal()
        self.assertNotIn(router.digest("ws", f"{p2}r1"), after_wipe["tasks"])
        self.assertEqual(
            set(after_wipe["dispatchRecords"]) - set(before_snapshot["dispatchRecords"]),
            set(),
        )

    def test_merge_owned_detects_conflicting_task_update(self):
        base_state = {
            "sessions": {"s1": {"profiles": {"at": 1}}},
            "tasks": {"t1": {"pending": {"stage": "create"}}},
            "workers": ["w1"],
            "dispatchRecords": {"w1": {"agent": "w1", "status": "completed"}},
        }
        baseline = router._snapshot_owned(base_state, "s1", "t1")
        cur_state = copy.deepcopy(base_state)
        cur_state["tasks"]["t1"]["pending"]["stage"] = "send"
        latest_conflict = copy.deepcopy(base_state)
        latest_conflict["tasks"]["t1"]["pending"]["stage"] = "other"
        with self.assertRaisesRegex(router.Blocked, "conflict"):
            router._merge_owned(latest_conflict, cur_state, baseline, "s1", "t1")

        latest_ok = copy.deepcopy(base_state)
        latest_ok["sessions"]["s2"] = {"profiles": {"at": 2}}
        latest_ok["tasks"]["t2"] = {"pending": {"stage": "create"}}
        latest_ok["workers"].append("w2")
        latest_ok["dispatchRecords"]["w2"] = {"agent": "w2", "status": "completed"}
        changed, _ = router._merge_owned(latest_ok, cur_state, baseline, "s1", "t1")
        self.assertTrue(changed)
        self.assertEqual(latest_ok["tasks"]["t1"]["pending"]["stage"], "send")
        self.assertEqual(latest_ok["tasks"]["t2"]["pending"]["stage"], "create")
        self.assertEqual(latest_ok["workers"], ["w1", "w2"])
        self.assertIn("w2", latest_ok["dispatchRecords"])

    def test_separate_open_file_descriptions_contend_on_flock(self):
        i1, p1 = self.make_impl("TASK-FD")
        lp = self.lock_path()
        with lp.open("a") as fd_ex:
            fcntl.flock(fd_ex, fcntl.LOCK_EX)
            done = threading.Event()
            res = []

            def run():
                res.append(
                    self.run_entry(
                        [
                            "dispatch",
                            "reader",
                            "--session",
                            i1,
                            "--workspace",
                            "ws",
                            "--task",
                            f"{p1}r1",
                            "--prompt-file",
                            str(self.sub_prompt),
                        ]
                    )
                )
                done.set()

            t = threading.Thread(target=run)
            t.start()
            time.sleep(0.1)
            self.assertFalse(done.is_set())
            fcntl.flock(fd_ex, fcntl.LOCK_UN)
            t.join(5)
        self.assertTrue(done.is_set())
        self.assertEqual(res[0][1], 0, res[0])


if __name__ == "__main__":
    unittest.main()
