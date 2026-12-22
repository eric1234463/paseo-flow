// Use the client shipped with the active Paseo CLI for settings missing from run.
const path = require("node:path");
const root = process.argv[2];
const {createHostClient} = require(path.join(root, "client/dist/node/index.js"));
const {readDaemonInstance} = require(path.join(root, "server/dist/server/server/daemon-instance.js"));
const {isUnixOwnerEndpoint} = require(path.join(root, "server/dist/server/server/owner-ipc.js"));

class MutationExpired extends Error {}

// Paseo 0.22.2 publishes sourced prompts as projected agent_message tool
// rows. The enqueue acknowledgement and the user-message timestamp are
// independent of that publication.
async function deliveredTurn(client, serverId, proof) {
  const {agentId, workspace, parentAgentId, sourceAgentId, messageId, tokenHash, issuedAtMs, requireActive} = proof;
  if (!Number.isSafeInteger(issuedAtMs) || typeof requireActive !== "boolean" ||
      typeof parentAgentId !== "string" || !parentAgentId) return null;
  const page = await client.fetchAgentTimeline(agentId, {
    direction: "tail", projection: "projected", limit: 64, wholeTurns: true,
  });
  if (page?.agentId !== agentId || page.projection !== "projected" || page.reset ||
      page.staleCursor || page.gap || page.hasNewer || !Array.isArray(page.entries) ||
      typeof page.epoch !== "string" || !page.epoch) return null;
  const inputs = page.entries.filter(({item}) => item?.type === "user_message" ||
    (item?.type === "tool_call" && (item.name === "agent_message" ||
      /^paseo-(?:agent-message|system|change-request):/.test(item.callId))));
  const latest = inputs.at(-1);
  const item = latest?.item;
  if (item?.type !== "tool_call" || item.name !== "agent_message" || item.status !== "completed" ||
      item.callId !== `paseo-agent-message:${messageId}` || item.agentMessage?.event !== "message" ||
      item.agentMessage.sender?.id !== sourceAgentId ||
      (item.agentMessage.sender.serverId !== undefined && item.agentMessage.sender.serverId !== serverId) ||
      typeof item.agentMessage.text !== "string" || typeof latest.turnId !== "string" || !latest.turnId ||
      !Number.isSafeInteger(latest.seqStart) || latest.seqStart < 0 ||
      latest.seqStart < (page.activeSegmentStartSeq ?? 0) ||
      page.retirements?.some(({retireFromSeq, seq}) => latest.seqStart >= retireFromSeq && latest.seqStart < seq) ||
      !(Date.parse(latest.timestamp) >= issuedAtMs) ||
      inputs.slice(0, -1).some(entry => entry.turnId === latest.turnId ||
        entry.item?.callId === item.callId)) return null;
  const matches = [...item.agentMessage.text.matchAll(/^Paseo Flow turn confirmation: ([0-9a-f]{32})$/gm)];
  if (matches.length !== 1 || require("node:crypto").createHash("sha256")
      .update(JSON.stringify([matches[0][1]])).digest("hex") !== tokenHash) return null;
  // Recheck the live turn after reading history. A finished Implementer
  // may receive its answer if that same input is still the latest one.
  const agent = (await client.fetchAgent(agentId))?.agent;
  if (agent?.id !== agentId || agent.workspaceId !== workspace || agent.archivedAt ||
      agent.labels?.["paseo.parent-agent-id"] !== parentAgentId ||
      (agent.labels["paseo.parent-server-id"] !== undefined && agent.labels["paseo.parent-server-id"] !== serverId) ||
      (page.agent?.id === agentId && page.agent.lastUserMessageAt !== agent.lastUserMessageAt)) return null;
  if (agent.activeTurn) {
    if (agent.status !== "running" || agent.activeTurn.turnId !== latest.turnId ||
        !(Date.parse(agent.activeTurn.startedAt) >= issuedAtMs)) return null;
  } else if (requireActive || agent.status !== "idle" || agent.nextTurnPending) {
    return null;
  }
  return {epoch: page.epoch, seq: latest.seqStart, turnId: latest.turnId};
}

async function main({home, serverId, request, clientIdPrefix}) {
  const {mutationDeadlineMs, ...rpcRequest} = request ?? {};
  if (mutationDeadlineMs !== undefined && (!Number.isSafeInteger(mutationDeadlineMs) || mutationDeadlineMs <= 0)) {
    throw new Error("Invalid local mutation deadline");
  }
  let attempted = false;
  const mutate = rpc => {
    if (mutationDeadlineMs !== undefined && Date.now() >= mutationDeadlineMs) {
      throw new MutationExpired();
    }
    attempted = true;
    return rpc();
  };
  const daemon = await readDaemonInstance(home);
  if (!serverId || daemon?.serverId !== serverId || daemon.uid !== process.getuid() ||
      !daemon.ownerEndpoint || !isUnixOwnerEndpoint(home, daemon.ownerEndpoint)) {
    throw new Error("Local Paseo owner endpoint unavailable");
  }
  const host = daemon.ownerEndpoint;
  const prefix = typeof clientIdPrefix === "string" && /^[a-z0-9-]+$/.test(clientIdPrefix)
    ? clientIdPrefix
    : "paseo-flow-";
  const client = createHostClient(host, {
    clientId: prefix + require("node:crypto").randomUUID(),
    clientType: "cli",
    connectTimeoutMs: 10000,
    reconnect: {enabled: false},
  });
  try {
    await client.connect();
    if (request?.verifyDeliveredTurn) {
      return await deliveredTurn(client, serverId, request.verifyDeliveredTurn);
    }
    if (request?.resumeCheck) {
      const {agentId, caller, workspace, labels} = request.resumeCheck;
      const a = (await client.fetchAgent(agentId)).agent;
      if (!caller || caller === agentId || a?.labels?.["paseo.parent-agent-id"] !== caller) return false;
      // Local CLI children can omit the server label. Verify the live caller on this owner endpoint.
      if (Object.hasOwn(a.labels, "paseo.parent-server-id")) {
        if (a.labels["paseo.parent-server-id"] !== serverId) return false;
      } else {
        const parent = (await client.fetchAgent(caller)).agent;
        if (parent?.id !== caller || parent.workspaceId !== workspace || parent.archivedAt ||
            !["running", "idle"].includes(parent.status)) return false;
      }
      const handle = a?.persistence;
      // A closed record without persistence can start a blank provider session.
      // Never export a session handle, prompt or provider metadata.
      return a?.id === agentId && a.workspaceId === workspace && a.status === "closed" &&
        !a.archivedAt && !a.activeTurn && a.waitingOn === 0 && a.pendingPermissions?.length === 0 &&
        (!a.requiresAttention || a.attentionReason === "finished") &&
        Object.entries(labels).every(([key, value]) => a.labels[key] === value) &&
        handle?.provider === a.provider && typeof handle.sessionId === "string" &&
        handle.sessionId.trim().length > 0 && Boolean(handle.nativeHandle);
    }
    if (request?.syncModel) {
      const {agentId, caller, workspace, labels, model, thinking, previous} = request.syncModel;
      const idle = async expected => {
        const a = (await client.fetchAgent(agentId)).agent;
        if (a?.id !== agentId || a.workspaceId !== workspace || a.provider !== "pi" ||
            a.status !== "idle" || a.model !== expected || a.activeTurn || a.waitingOn !== 0 ||
            a.pendingPermissions?.length !== 0 ||
            (a.requiresAttention && a.attentionReason !== "finished") || a.archivedAt ||
            a.labels?.["paseo.parent-agent-id"] !== caller ||
            Object.entries(labels).some(([key, value]) => a.labels[key] !== value)) {
          throw new Error("Resident changed before sync");
        }
        return a;
      };
      await idle(previous);
      if (previous !== model) await mutate(() => client.setAgentModel(agentId, model));
      const current = await idle(model);
      if (thinking && current.thinkingOptionId !== thinking) {
        await mutate(() => client.setAgentThinkingOption(agentId, thinking));
      }
      await idle(model);
      return {agentId};
    }
    if (request?.sendPrompt) {
      if (mutationDeadlineMs === undefined) throw new Error("Missing prompt deadline");
      const {agentId, callerAgentId, prompt, activeTurnBehavior, messageId} = request.sendPrompt;
      const result = await mutate(() => client.sendAgentMessage(agentId, prompt, {
        sourceAgentId: callerAgentId, activeTurnBehavior,
        ...(messageId ? {messageId} : {}),
      }));
      if (!["sent", "queued"].includes(result?.deliveryStatus)) {
        throw new Error("Unverified Paseo send acknowledgement");
      }
      if (messageId && result.messageId !== messageId) {
        throw new Error("Unverified Paseo message identity");
      }
      return {agentId, success: true, deliveryStatus: result.deliveryStatus};
    }
    if (request) {
      const agent = await mutate(() => client.createAgent(rpcRequest));
      return {agentId: agent.id};
    }
    const data = await client.getDaemonConfig();
    return {profiles: data.config.agentProfiles};
  } catch (error) {
    // A deadline after an earlier RPC is a partial sync, never an unsent operation.
    if (error instanceof MutationExpired && !attempted) return {mutationExpired: true};
    throw error;
  } finally {
    await client.close();
  }
}

main(JSON.parse(require("node:fs").readFileSync(0, "utf8")))
  .then(result => console.log(JSON.stringify(result)))
  .catch(e => {
    console.error(e.name);
    process.exitCode = 1;
  });
