"""Real client helper against projected Paseo 0.22.2 history and a fake owner endpoint."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from paseo_flow.router import digest

SOURCE = "00000000-0000-4000-8000-000000000001"
RECIPIENT = "00000000-0000-4000-8000-000000000002"
MESSAGE = "00000000-0000-4000-8000-000000000003"
TOKEN = "7" * 32


class DeliveredTurnTests(unittest.TestCase):
    def setUp(self):
        self.node = shutil.which("node")
        if self.node is None:
            self.skipTest("node unavailable")
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        client = self.root / "client/dist/node"
        server = self.root / "server/dist/server/server"
        client.mkdir(parents=True)
        server.mkdir(parents=True)
        (server / "daemon-instance.js").write_text(
            "exports.readDaemonInstance = async () => ({serverId:'srv', uid:process.getuid(), ownerEndpoint:'fixture',"
            " pid:JSON.parse(process.env.FIXTURE).daemonPid});"
        )
        (server / "owner-ipc.js").write_text("exports.isUnixOwnerEndpoint = () => true;")
        (client / "index.js").write_text("""
const fixture = JSON.parse(process.env.FIXTURE);
let page = fixture.page;
exports.createHostClient = () => ({
    connect: async () => {},
    close: async () => {},
    fetchAgentTimeline: async (id, options) => {
        if (id !== fixture.agent.id || options.direction !== "tail" ||
            options.projection !== "projected" || !options.wholeTurns) throw Error("bad history request");
        return structuredClone({agent: fixture.agent, ...page});
    },
    fetchAgent: async () => {
        await Promise.resolve();
        // Delivery commits during the intervening snapshot RPC. A sourced
        // steer adds a history row without changing the active turn or user timestamp.
        if (fixture.afterFetchAgent) page = fixture.afterFetchAgent;
        return {agent: structuredClone(fixture.agent)};
    },
    sendAgentMessage: async (id, text, options) => {
        if (id !== fixture.agent.id || options.sourceAgentId !== fixture.source ||
            options.activeTurnBehavior !== "queue" || options.messageId !== fixture.messageId) {
            throw Error("bad send request");
        }
        return {deliveryStatus: "queued", messageId: fixture.acknowledgementId};
    },
});
""")
        self.text = f"Fixture brief\nPaseo Flow turn confirmation: {TOKEN}"
        self.entry = {
            "provider": "pi", "seqStart": 4, "seqEnd": 5, "sourceSeqRanges": [{"startSeq": 4, "endSeq": 5}],
            "turnId": "turn-4", "timestamp": "2026-12-22T01:00:01.000Z", "collapsed": [],
            "item": {
                "type": "tool_call", "name": "agent_message", "status": "completed", "error": None,
                "callId": f"paseo-agent-message:{MESSAGE}",
                "agentMessage": {"event": "message", "sender": {"id": SOURCE, "title": "fixture"}, "text": self.text},
                "detail": {"type": "plain_text", "text": self.text, "icon": "bot"},
            },
        }
        self.page = {
            "agentId": RECIPIENT, "direction": "tail", "projection": "projected", "epoch": "history-1",
            "reset": False, "staleCursor": False, "gap": False, "hasOlder": False, "hasNewer": False,
            "activeSegmentStartSeq": 0, "entries": [self.entry],
        }
        self.agent = {
            "id": RECIPIENT, "workspaceId": "ws", "provider": "pi", "status": "running",
            "lastUserMessageAt": None,
            "labels": {"paseo.parent-agent-id": SOURCE},
            "activeTurn": {"turnId": "turn-4", "startedAt": "2026-12-22T01:00:00.999Z"},
        }
        self.proof = dict(
            agentId=RECIPIENT, workspace="ws", parentAgentId=SOURCE, sourceAgentId=SOURCE, messageId=MESSAGE,
            tokenHash=digest(TOKEN), issuedAtMs=1797901200000, requireActive=True,
        )
        self.marker = {"epoch": "history-1", "seq": 4, "turnId": "turn-4"}
        self.after_fetch_agent = None
        self.daemon_pid = 100

    def client(self, request, *, ack_id=MESSAGE):
        script = Path(__file__).resolve().parents[1] / "paseo_flow/paseo_client.cjs"
        fixture = {"page": self.page, "agent": self.agent, "source": SOURCE,
                   "messageId": MESSAGE, "acknowledgementId": ack_id,
                   "afterFetchAgent": self.after_fetch_agent, "daemonPid": self.daemon_pid}
        return subprocess.run(
            [self.node, str(script), str(self.root)], text=True, capture_output=True, timeout=10,
            env={**os.environ, "FIXTURE": json.dumps(fixture)},
            input=json.dumps({"home": str(self.root), "serverId": "srv", "request": request}),
        )

    def marker_for(self, **overrides):
        result = self.client({"verifyDeliveredTurn": {**self.proof, **overrides}})
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_actual_agent_message_marker_for_pi_and_codex_without_user_timestamp(self):
        for provider in ("pi", "codex", "antigravity"):
            with self.subTest(provider=provider):
                self.agent["provider"] = self.entry["provider"] = provider
                self.assertEqual(self.marker_for(), self.marker)

    def add_running_invocation(self, args, *, server="fixture", tool="dispatch"):
        self.agent["provider"] = self.entry["provider"] = "codex"
        row = {
            **self.entry, "seqStart": 6, "seqEnd": 6, "sourceSeqRanges": [{"startSeq": 6, "endSeq": 6}],
            "item": {
                "type": "tool_call", "callId": "fixture-call", "name": f"{server}.{tool}", "status": "running",
                "error": None, "mcp": {"server": server, "tool": tool},
                "detail": {"type": "unknown", "input": args, "output": None},
            },
        }
        self.page["entries"].append(row)
        return row

    def test_running_invocation_is_exact_and_current_on_both_reads(self):
        arguments = {"workspace": "ws", "task": "task", "message": "synthetic", "role": "reader"}
        call = self.add_running_invocation(arguments)
        proof = {"server": "fixture", "tool": "dispatch", "args": arguments, "daemonPid": self.daemon_pid}
        self.assertEqual(self.marker_for(invocation=proof), {
            **self.marker, "invocation": {"callId": "fixture-call", "seq": 6},
        })
        for changes in (
            {"server": "other"}, {"tool": "other"}, {"daemonPid": 101},
            {"args": {**arguments, "message": "different"}}, {"args": {**arguments, "extra": True}},
        ):
            with self.subTest(changes=changes):
                self.assertIsNone(self.marker_for(invocation={**proof, **changes}))
        self.assertIsNone(self.marker_for(invocation=proof, requireActive=False))

        for late in (
            None, {**call, "turnId": "old"}, {**call, "item": {**call["item"], "status": "completed"}},
            {**call, "item": {**call["item"], "callId": "replacement"}},
        ):
            with self.subTest(late=late):
                self.after_fetch_agent = {**self.page, "entries": [self.entry] + ([late] if late else [])}
                self.assertIsNone(self.marker_for(invocation=proof))
        self.after_fetch_agent = None
        self.page["entries"].append({**call, "seqStart": 7, "seqEnd": 7,
                                     "item": {**call["item"], "callId": "duplicate"}})
        self.assertIsNone(self.marker_for(invocation=proof))
        self.after_fetch_agent = {**self.page, "entries": [self.entry, call]}
        self.assertIsNone(self.marker_for(invocation=proof))
        self.page["entries"] = [self.entry]
        self.assertEqual(self.marker_for(invocation=proof), {
            **self.marker, "invocation": {"callId": "fixture-call", "seq": 6},
        })

    def test_admission_and_legacy_user_logs_do_not_prove_delivery(self):
        self.page["entries"] = []
        self.assertIsNone(self.marker_for())
        self.page["entries"] = [{**self.entry, "item": {"type": "user_message", "text": self.text}}]
        self.assertIsNone(self.marker_for())

    def test_requires_source_message_nonce_and_current_turn_independently(self):
        for data in ({"sourceAgentId": RECIPIENT}, {"parentAgentId": RECIPIENT},
                     {"messageId": SOURCE}, {"tokenHash": digest("old")},
                     {"issuedAtMs": self.proof["issuedAtMs"] + 1001}, {"workspace": "wrong"}):
            with self.subTest(data=data):
                self.assertIsNone(self.marker_for(**data))
        self.agent["activeTurn"]["turnId"] = "later-turn"
        self.assertIsNone(self.marker_for())

    def test_same_agent_id_from_foreign_server_cannot_confirm_local_delivery(self):
        sender = self.entry["item"]["agentMessage"]["sender"]
        sender["serverId"] = "remote"
        self.assertIsNone(self.marker_for())
        sender["serverId"] = "srv"
        self.assertEqual(self.marker_for(), self.marker)

    def test_prior_input_or_rewind_does_not_prove_the_current_turn(self):
        self.page["entries"].append({**self.entry, "seqStart": 7,
                                     "item": {"type": "user_message", "text": "later input"}})
        self.assertIsNone(self.marker_for())
        self.page["entries"].pop()
        self.page["retirements"] = [{"retireFromSeq": 4, "seq": 7}]
        self.assertIsNone(self.marker_for())

    def test_peer_steer_during_snapshot_invalidates_the_original_input(self):
        later = {
            **self.entry, "seqStart": 5, "seqEnd": 6,
            "item": {
                **self.entry["item"], "callId": f"paseo-agent-message:{SOURCE}",
                "agentMessage": {"event": "message", "sender": {"id": SOURCE}, "text": "Later input"},
            },
        }
        self.after_fetch_agent = {**self.page, "entries": [self.entry, later]}
        for require_active in (True, False):
            with self.subTest(require_active=require_active):
                self.assertIsNone(self.marker_for(requireActive=require_active))

    def test_terminal_tool_output_during_snapshot_keeps_the_same_input(self):
        later = {
            **self.entry, "seqStart": 5, "seqEnd": 6,
            "item": {
                "type": "tool_call", "callId": "provider-call-5", "name": "agent_message",
                "status": "completed", "detail": {"type": "plain_text", "text": "Tool output"},
            },
        }
        self.after_fetch_agent = {**self.page, "entries": [self.entry, later]}
        self.assertEqual(self.marker_for(), self.marker)

    def test_projected_lookup_request_arguments_are_not_a_new_user_input(self):
        for name in ("dash_pair.lookup_request", "mcp__dash_pair__lookup_request"):
            with self.subTest(name=name):
                self.after_fetch_agent = {**self.page, "entries": [self.entry, {
                    **self.entry, "seqStart": 5, "seqEnd": 6,
                    "item": {
                        "type": "tool_call", "callId": "provider-mcp-5", "name": name, "status": "running",
                        "detail": {"type": "unknown", "input": {"message": "Synthetic ticket", "lookup": "fixture"}},
                    },
                }]}
                self.assertEqual(self.marker_for(), self.marker)

    def test_final_history_must_confirm_the_exact_input_in_the_same_epoch(self):
        item = {**self.entry["item"], "agentMessage": {
            **self.entry["item"]["agentMessage"], "text": "Changed brief\n" + self.text,
        }}
        for changes in (
            {"epoch": "replacement"},
            {"agentId": SOURCE},
            {"gap": True},
            {"entries": []},
            {"entries": [{**self.entry, "item": item}]},
            {"entries": [self.entry, {**self.entry, "seqStart": 5, "seqEnd": 6}]},
            {"entries": [{**self.entry, "turnId": "other-turn"}]},
        ):
            with self.subTest(changes=changes):
                self.after_fetch_agent = {**self.page, **changes}
                self.assertIsNone(self.marker_for())

    def test_final_history_must_identify_the_same_participant_and_live_turn(self):
        for snapshot in (
            None,
            {**self.agent, "workspaceId": "other"},
            {**self.agent, "labels": {"paseo.parent-agent-id": RECIPIENT}},
            {**self.agent, "activeTurn": {**self.agent["activeTurn"], "turnId": "other-turn"}},
        ):
            with self.subTest(snapshot=snapshot):
                self.after_fetch_agent = {**self.page, "agent": snapshot}
                self.assertIsNone(self.marker_for())

    def test_finished_turn_is_only_observable_for_remote_followup(self):
        self.agent.update(activeTurn=None, status="idle")
        self.assertIsNone(self.marker_for())
        self.assertEqual(self.marker_for(requireActive=False), self.marker)
        self.agent["nextTurnPending"] = True
        self.assertIsNone(self.marker_for(requireActive=False))

    def test_correlated_send_keeps_queued_status_and_requires_exact_ack(self):
        request = {
            "sendPrompt": {"agentId": RECIPIENT, "callerAgentId": SOURCE, "prompt": self.text,
                           "activeTurnBehavior": "queue", "messageId": MESSAGE},
            "mutationDeadlineMs": 8_000_000_000_000,
        }
        self.assertEqual(json.loads(self.client(request).stdout),
                         {"agentId": RECIPIENT, "success": True, "deliveryStatus": "queued"})
        self.assertNotEqual(self.client(request, ack_id=SOURCE).returncode, 0)
