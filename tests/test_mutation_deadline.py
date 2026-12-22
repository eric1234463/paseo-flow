"""Check the real client script and transport against an isolated fake owner endpoint."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from paseo_flow import paseo_transport as transport, router

CALLER = "00000000-0000-4000-8000-000000000001"
TARGET = "00000000-0000-4000-8000-000000000002"
DEADLINE = 2000


class TransportDeadlineTests(unittest.TestCase):
    def test_discovery_and_status_do_not_cross_deadline_into_client(self):
        for operation, slow_step, args in (
            ("create_agent", "workspace", dict(workspaceId="ws", title="test", provider="pi/m",
                                             callerAgentId=CALLER, labels={router.REQUEST: "req"})),
            ("create_agent", "status", dict(workspaceId="ws", title="test", provider="pi/m",
                                          callerAgentId=CALLER, labels={router.REQUEST: "req"})),
            ("sync_model", "status", dict(agentId=TARGET)),
            ("send_agent_prompt", "status", dict(agentId=TARGET, callerAgentId=CALLER,
                                                 prompt="fixture", activeTurnBehavior="queue")),
        ):
            with self.subTest(operation=operation, slow_step=slow_step):
                clock = 1

                def cwd(*_args, **_kwargs):
                    nonlocal clock
                    if slow_step == "workspace":
                        clock = 2
                    return "/fixture"

                def cli(*_args):
                    nonlocal clock
                    if slow_step == "status":
                        clock = 2
                    return {}

                def forbidden(*_args):
                    self.fail("expired request reached the client")

                config = transport.TransportConfig(cli_fn=cli, client_fn=forbidden)
                with (patch.dict(os.environ, {}, clear=True),
                      patch("time.time", lambda: clock), patch.object(transport, "_workspace_cwd", cwd)):
                    with self.assertRaisesRegex(router.Blocked, "expired"):
                        transport.call(operation, config=config, mutationDeadlineMs=DEADLINE, **args)

    def test_guarded_prompt_uses_owner_client_and_preserves_source_and_behavior(self):
        request = {
            "mutationDeadlineMs": DEADLINE,
            "sendPrompt": {"agentId": TARGET, "callerAgentId": CALLER,
                           "prompt": "fixture", "activeTurnBehavior": "queue"},
        }
        calls = []

        def client(_status, request):
            calls.append(request)
            return {"agentId": TARGET, "deliveryStatus": "queued", "success": True}

        def cli(*args):
            self.assertEqual(args, ("status",))
            return {}

        with patch.dict(os.environ, {"PASEO_AGENT_ID": CALLER}, clear=True), patch("time.time", lambda: 1):
            result = transport.call(
                "send_agent_prompt", config=transport.TransportConfig(cli_fn=cli, client_fn=client),
                mutationDeadlineMs=DEADLINE, **request["sendPrompt"],
            )
        self.assertEqual(calls, [request])
        self.assertEqual(result["deliveryStatus"], "queued")

    def test_create_and_sync_pass_deadline_only_to_local_client_and_report_known_refusal(self):
        calls = []

        def client(_status, request):
            calls.append(request)
            return {"mutationExpired": True}

        config = transport.TransportConfig(cli_fn=lambda *_: {}, client_fn=client)
        create = dict(workspaceId="ws", title="test", provider="pi/m", callerAgentId=CALLER,
                      labels={router.REQUEST: "req"})
        with (patch.dict(os.environ, {}, clear=True), patch("time.time", lambda: 1),
              patch.object(transport, "_workspace_cwd", return_value="/fixture")):
            for operation, args in (("create_agent", create), ("sync_model", {"agentId": TARGET})):
                with self.assertRaises(router.MutationExpired):
                    transport.call(operation, config=config, mutationDeadlineMs=DEADLINE, **args)
        self.assertEqual([call["mutationDeadlineMs"] for call in calls], [DEADLINE, DEADLINE])
        self.assertEqual(calls[0]["idempotencyKey"], "req")
        self.assertEqual(calls[1]["syncModel"], {"agentId": TARGET})


class ClientDeadlineTests(unittest.TestCase):
    def setUp(self):
        self.node = shutil.which("node")
        if self.node is None:
            self.skipTest("node unavailable")
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.events = self.root / "events"
        client = self.root / "client/dist/node"
        server = self.root / "server/dist/server/server"
        client.mkdir(parents=True)
        server.mkdir(parents=True)
        (server / "daemon-instance.js").write_text("""
exports.readDaemonInstance = async () => {
  await Promise.resolve();
  if (process.env.SLOW === 'daemon') Date.now = () => 2000;
  return {serverId: 'srv', uid: process.getuid(), ownerEndpoint: 'fixture'};
};
""")
        (server / "owner-ipc.js").write_text("exports.isUnixOwnerEndpoint = () => true;")
        (client / "index.js").write_text("""
const fs = require('node:fs');
Date.now = () => 1000;
const step = async phase => {
  await Promise.resolve();
  if (process.env.SLOW === phase) Date.now = () => 2000;
};
const note = (method, ...args) => fs.appendFileSync(process.env.EVENTS, JSON.stringify([method, ...args])+'\\n');
exports.createHostClient = () => {
  let model = 'old';
  let thinkingOptionId = 'old';
  let reads = 0;
  return {
    connect: () => step('connect'),
    close: async () => {},
    createAgent: async request => { note('create', request); return {id: 'made'}; },
    fetchAgent: async id => {
      await step('idle'+(++reads));
      return {agent: {id, model, thinkingOptionId, workspaceId: 'ws', status: 'idle', provider: 'pi',
                      waitingOn: 0, pendingPermissions: [], labels: {'paseo.parent-agent-id': process.env.CALLER}}};
    },
    setAgentModel: async (id, next) => { note('model', id, next); model = next; await step('model'); },
    setAgentThinkingOption: async (id, next) => { note('thinking', id, next); thinkingOptionId = next; },
    sendAgentMessage: async (id, message, options) => {
      note('send', id, message, options); await step('accepted'); return {deliveryStatus: 'queued'};
    },
  };
};
""")

    def client(self, request, slow=""):
        self.events.unlink(missing_ok=True)
        script = Path(__file__).resolve().parents[1] / "paseo_flow/paseo_client.cjs"
        result = subprocess.run(
            [self.node, str(script), str(self.root)], text=True, capture_output=True, timeout=10,
            input=json.dumps({"home": str(self.root), "serverId": "srv", "request": request}),
            env={**os.environ, "SLOW": slow, "EVENTS": str(self.events), "CALLER": CALLER},
        )
        events = [json.loads(line) for line in self.events.read_text().splitlines()] if self.events.exists() else []
        return result, events

    def test_create_checks_deadline_after_daemon_read_and_connect(self):
        request = {"title": "fixture", "mutationDeadlineMs": DEADLINE}
        for slow in ("daemon", "connect"):
            with self.subTest(slow=slow):
                result, events = self.client(request, slow)
                self.assertEqual(events, [])
                self.assertEqual(json.loads(result.stdout), {"mutationExpired": True})
        result, events = self.client(request)
        self.assertEqual(json.loads(result.stdout), {"agentId": "made"})
        self.assertEqual(events, [["create", {"title": "fixture"}]])
        result, events = self.client({"title": "ordinary"}, "connect")
        self.assertEqual(json.loads(result.stdout), {"agentId": "made"})
        self.assertEqual(events, [["create", {"title": "ordinary"}]])

    def test_sync_checks_before_model_and_thinking_including_thinking_only(self):
        sync = dict(agentId=TARGET, caller=CALLER, workspace="ws", labels={}, model="new",
                    previous="old", thinking="high")
        request = {"syncModel": sync, "mutationDeadlineMs": DEADLINE}
        _, events = self.client(request, "idle1")
        self.assertEqual(events, [])
        for slow in ("idle2", "model"):
            with self.subTest(slow=slow):
                result, events = self.client(request, slow)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(events, [["model", TARGET, "new"]])
        _, events = self.client({**request, "syncModel": {**sync, "model": "old"}}, "idle2")
        self.assertEqual(events, [])
        result, events = self.client(request)
        self.assertEqual(json.loads(result.stdout), {"agentId": TARGET})
        self.assertEqual(events, [["model", TARGET, "new"], ["thinking", TARGET, "high"]])

    def test_send_checks_after_connect_and_passes_only_native_options(self):
        request = {"sendPrompt": dict(agentId=TARGET, callerAgentId=CALLER, prompt="fixture",
                                     activeTurnBehavior="queue"), "mutationDeadlineMs": DEADLINE}
        _, events = self.client(request, "connect")
        self.assertEqual(events, [])
        for slow in ("", "accepted"):
            with self.subTest(slow=slow):
                result, events = self.client(request, slow)
                self.assertEqual(json.loads(result.stdout),
                                 {"agentId": TARGET, "success": True, "deliveryStatus": "queued"})
                self.assertEqual(events, [["send", TARGET, "fixture", {
                    "sourceAgentId": CALLER, "activeTurnBehavior": "queue",
                }]])
