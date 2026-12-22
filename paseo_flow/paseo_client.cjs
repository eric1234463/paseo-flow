// Use the client shipped with the active Paseo CLI for settings missing from run.
const path = require("node:path");
const {isDeepStrictEqual} = require("node:util");
const root = process.argv[2];
const {createHostClient} = require(path.join(root, "client/dist/node/index.js"));
const {readDaemonInstance} = require(path.join(root, "server/dist/server/server/daemon-instance.js"));
const {isUnixOwnerEndpoint} = require(path.join(root, "server/dist/server/server/owner-ipc.js"));

class MutationExpired extends Error {}

// Paseo 0.22.2 publishes sourced prompts as projected agent_message tool
// rows. The enqueue acknowledgement and the user-message timestamp are
// independent of that publication.
function deliveredInput(page, serverId, proof) {
  const {agentId, sourceAgentId, messageId, tokenHash, issuedAtMs} = proof;
  if (page?.agentId !== agentId || page.projection !== "projected" || page.direction !== "tail" ||
      page.reset !== false || page.staleCursor !== false || page.gap !== false || page.hasNewer !== false ||
      !Array.isArray(page.entries) || page.entries.some(entry => !entry?.item) ||
      typeof page.epoch !== "string" || !page.epoch) return null;
  const inputs = page.entries.filter(({item}) => item?.type === "user_message" ||
    (item?.type === "tool_call" && (item.agentMessage ||
      /^paseo-(?:agent-message|system|change-request):/.test(item.callId))));
  if (inputs.some(({seqStart}, index) => !Number.isSafeInteger(seqStart) || seqStart < 0 ||
      (index > 0 && seqStart <= inputs[index - 1].seqStart))) return null;
  const latest = inputs.at(-1);
  const item = latest?.item;
  if (item?.type !== "tool_call" || item.name !== "agent_message" || item.status !== "completed" ||
      item.callId !== `paseo-agent-message:${messageId}` || item.agentMessage?.event !== "message" ||
      item.agentMessage.sender?.id !== sourceAgentId ||
      (item.agentMessage.sender.serverId !== undefined && item.agentMessage.sender.serverId !== serverId) ||
      typeof item.agentMessage.text !== "string" || typeof latest.turnId !== "string" || !latest.turnId ||
      !Number.isSafeInteger(latest.seqEnd) || latest.seqEnd < latest.seqStart ||
      latest.seqStart < (page.activeSegmentStartSeq ?? 0) ||
      page.retirements?.some(({retireFromSeq, seq}) => latest.seqStart >= retireFromSeq && latest.seqStart < seq) ||
      !(Date.parse(latest.timestamp) >= issuedAtMs) ||
      inputs.slice(0, -1).some(entry => entry.turnId === latest.turnId ||
        entry.item?.callId === item.callId)) return null;
  const matches = [...item.agentMessage.text.matchAll(/^Paseo Flow turn confirmation: ([0-9a-f]{32})$/gm)];
  if (matches.length !== 1 || require("node:crypto").createHash("sha256")
      .update(JSON.stringify([matches[0][1]])).digest("hex") !== tokenHash) return null;
  return {
    marker: {epoch: page.epoch, seq: latest.seqStart, turnId: latest.turnId},
    seqEnd: latest.seqEnd,
    timestamp: latest.timestamp,
    sourceServerId: item.agentMessage.sender.serverId,
    text: item.agentMessage.text,
  };
}

function matchesDeliveryAgent(agent, serverId, proof, marker) {
  const {agentId, workspace, parentAgentId, issuedAtMs, requireActive} = proof;
  if (agent?.id !== agentId || agent.workspaceId !== workspace || agent.archivedAt ||
      agent.labels?.["paseo.parent-agent-id"] !== parentAgentId ||
      (agent.labels["paseo.parent-server-id"] !== undefined &&
       agent.labels["paseo.parent-server-id"] !== serverId)) return false;
  if (agent.activeTurn) {
    return agent.status === "running" && agent.activeTurn.turnId === marker.turnId &&
      Date.parse(agent.activeTurn.startedAt) >= issuedAtMs;
  }
  // A finished Implementer may receive its answer if that same input is still the latest one.
  return !requireActive && agent.status === "idle" && !agent.nextTurnPending;
}

function runningInvocation(page, input, invocation) {
  const {server, tool, args} = invocation;
  const running = page.entries.filter(({item, turnId}) =>
    turnId === input.marker.turnId && item.type === "tool_call" && item.status === "running" &&
    item.mcp?.server === server && item.mcp.tool === tool && isDeepStrictEqual(item.detail?.input, args));
  if (running.length === 0) return undefined;
  const row = running.length === 1 ? running[0] : null;
  if (row?.provider !== "codex" || typeof row.item.callId !== "string" || !row.item.callId ||
      row.item.detail?.type !== "unknown" || row.item.detail.output !== null || row.item.error !== null ||
      !Number.isSafeInteger(row.seqStart) || row.seqStart <= input.seqEnd ||
      !Number.isSafeInteger(row.seqEnd) || row.seqEnd < row.seqStart ||
      !(Date.parse(row.timestamp) >= Date.parse(input.timestamp)) ||
      page.retirements?.some(({retireFromSeq, seq}) => row.seqStart >= retireFromSeq && row.seqStart < seq) ||
      page.entries.some(other => other !== row && other.item.callId === row.item.callId)) return null;
  return {callId: row.item.callId, seq: row.seqStart};
}

async function deliveredTurn(client, serverId, proof) {
  const {agentId, parentAgentId, issuedAtMs, requireActive, invocation} = proof;
  if (!Number.isSafeInteger(issuedAtMs) || typeof requireActive !== "boolean" ||
      typeof parentAgentId !== "string" || !parentAgentId) return null;
  const tail = {direction: "tail", projection: "projected", limit: 64, wholeTurns: true};
  const page = await client.fetchAgentTimeline(agentId, tail);
  const input = deliveredInput(page, serverId, proof);
  if (!input) return null;

  const agent = (await client.fetchAgent(agentId))?.agent;
  if (!matchesDeliveryAgent(agent, serverId, proof, input.marker) ||
      (page.agent?.id === agentId && page.agent.lastUserMessageAt !== agent.lastUserMessageAt)) return null;

  // A peer steer can add an input during fetchAgent without changing the turn
  // ID or lastUserMessageAt. Make the final read a fresh projected tail.
  const finalPage = await client.fetchAgentTimeline(agentId, tail);
  const finalInput = deliveredInput(finalPage, serverId, proof);
  if (!finalInput || !isDeepStrictEqual(input, finalInput)) return null;
  const finalAgent = finalPage.agent;
  if (!matchesDeliveryAgent(finalAgent, serverId, proof, finalInput.marker) ||
      finalAgent.status !== agent.status || finalAgent.provider !== agent.provider ||
      finalAgent.activeTurn?.startedAt !== agent.activeTurn?.startedAt ||
      finalAgent.lastUserMessageAt !== agent.lastUserMessageAt) return null;
  if (invocation !== undefined) {
    if (!requireActive || finalAgent.provider !== "codex") return null;
    const initialCall = runningInvocation(page, input, invocation);
    const finalCall = runningInvocation(finalPage, finalInput, invocation);
    // Codex emits the started notification separately from the stdio call.
    // A start may appear between the two reads. Observed ambiguity or a
    // changed call must still fail closed.
    if (initialCall === null || !finalCall || (initialCall && !isDeepStrictEqual(initialCall, finalCall))) return null;
    return {...finalInput.marker, invocation: finalCall};
  }
  return finalInput.marker;
}

async function main({home, serverId, request, clientIdPrefix}) {
  const {mutationDeadlineMs, expectedDaemonPid, ...rpcRequest} = request ?? {};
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
  if (expectedDaemonPid !== undefined && (
    !Number.isSafeInteger(expectedDaemonPid) || expectedDaemonPid <= 1 || expectedDaemonPid !== daemon.pid
  )) throw new Error("Local Paseo owner changed before mutation");
  const invocation = request?.verifyDeliveredTurn?.invocation;
  if (invocation !== undefined && (
    !Number.isSafeInteger(invocation?.daemonPid) || invocation.daemonPid <= 1 || invocation.daemonPid !== daemon.pid
  )) return null;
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
