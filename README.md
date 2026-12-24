# Paseo Flow

A local CLI for delegating work from one [Paseo](https://paseo.sh) agent to another. Give a task a stable key, choose a role, and let Paseo Flow find an eligible profile, verify the parent and deliver the brief. Follow-up requests can reuse the same worker.

**Experimental · macOS · Paseo Desktop 0.22.0 · Python 3.11+**

An independent project. Requires a local Paseo daemon and the CLI shipped with the desktop app.

```text
Coordinator
├── Implementer A ── Reader
├── Implementer B ── Small Implementer
└── Reviewer ─────── same reviewer for follow-up changes
```

Two implementers can dispatch their helpers concurrently. Each helper stays in its parent's workspace and task. Only the coordinator requests independent reviews.

## Install

```sh
git clone https://github.com/eric1234463/paseo-flow.git
cd paseo-flow
python3 -m venv .venv
. .venv/bin/activate
python -m pip install .
paseo-flow --help
paseo --version
```

Install into an environment accessible to the agents that will run the commands. For example, use `pipx install .` if the agents share your user PATH. The package includes a small JavaScript bridge that runs through Paseo Desktop's helper. No separate Node installation is needed.

## Try a read-only task

1. Configure a profile named **Reader** in Paseo. Use read-only permissions. Its provider must be available and have a known usage source.
2. Open a top-level agent in the target workspace. Run the following in that agent's shell. The preview queries local state without creating a worker or sending a brief.

```sh
: "${PASEO_AGENT_ID:?Run inside your Paseo coordinator}"
: "${PASEO_WORKSPACE_ID:?Set the workspace ID from paseo workspace ls}"
brief=$(mktemp)
printf '%s\n' 'Read README.md and list the documented prerequisites. Do not edit files.' > "$brief"

paseo-flow dispatch reader --workspace "$PASEO_WORKSPACE_ID" \
  --task docs-lookup --prompt-file "$brief" --prepare-notify
```

3. Check the selected profile and action. To proceed, run the same command with `--await-notify` in place of `--prepare-notify`.

```sh
paseo-flow dispatch reader --workspace "$PASEO_WORKSPACE_ID" \
  --task docs-lookup --prompt-file "$brief" --await-notify
```

4. If the result says `subscribe` and `sent: false`, ask the **same coordinator** to call its agent-scoped Paseo `subscribe_agent` tool with the returned child ID. Repeat the identical command. If the tool is unavailable, stop here. The router checks the subscription before sending.
5. A successful `create` or `reuse` acknowledges that Paseo accepted the prompt. When present, `deliveryStatus: "sent"` is a send acknowledgement and `deliveryStatus: "queued"` acknowledges queue admission. Neither means the child has finished. An identical request returns `already-sent`, even if `--behavior` changes. It preserves the original `deliveryStatus` if recorded; older receipts may omit it. For a new question, change the brief and keep the task key. Remove the temporary file once delivery is settled.

New dispatches default to `--behavior steer`: when the provider supports steering, a prompt can join the running turn; otherwise Paseo may queue it. Use `--behavior queue` to wait for the running turn to finish instead.

## Routing

The default profile names are case-sensitive. Configure only the roles you need.

| CLI role | First profile | Typical task |
| --- | --- | --- |
| `reader`, `Explore` | Reader | Find code or read documentation |
| `implementer`, `implementation-agent` | Implementer | Develop and test one change |
| `fast-implementer`, `complex-implementer` | Fast Implementer, Complex Implementer | Select an implementation tier |
| `small-implementer` | Small Implementer | Make a bounded change without further delegation |
| `reviewer`, `diff-review-agent` | Reviewer | Independently review a change |
| `advisor`, `plan-check-agent` | Advisor | Evaluate a plan or decision |

Set permissions in Paseo itself. The router checks names, provider availability and usage. A role description cannot enforce filesystem access.

**Check profile permissions before dispatch.** Without a route override, a
profile called `Reader - Research` also qualifies as a fallback for Reader.
The same `Tier - Name` convention applies to other default profiles.
A single line in a custom profile's Paseo Notes can specify the role instead:

```text
paseo-flow: role=reader priority=10
```

Roles with the same default profile list share these additions. Priorities
below 100 run before the defaults, and 100 or higher run after them. The
default priority is 100. An optional `usage=source-a,source-b` adds checks
to an existing usage mapping. It cannot establish a missing mapping or
disable checks. A route override replaces automatic name and role matching
for that role. Preview the selection before granting a task.

To use existing profile names, add an ordered list to `~/.config/paseo-flow/routes.json`. For example, map the reader role to two profiles you already have.

```json
{
  "reader": ["Research", "Backup Research"]
}
```

When automatic provider matching is insufficient, create `~/.config/paseo-flow/usage-sources.json`. Replace the placeholders with a provider/model pair and its actual usage source ID.

```json
{
  "provider/model": ["source-id"]
}
```

Unknown mappings and stale reports can block selection. Use `--refresh` after updating profiles. Use `--quota-failed PROFILE` only after a confirmed failure to continue with an eligible fallback.

To override a role prompt, put a nonempty Markdown file in
`~/.config/paseo-flow/roles/`, for example `Explore.md`. The filename must
match the CLI role. The file replaces the bundled prompt for that role.
Review these files before use. New agents receive the selected profile's
system prompt, the role prompt, and any missing fixed role rules. The
launch keeps the profile's mode, model options, and thinking settings.

### Concurrent helpers

For follow-ups, keep the original coordinator, workspace, role, task key
and role prompt. A different task key or implementation tier can start a new
agent with an empty context. Put new instructions in the brief. Check
`--prepare-notify` for `reuse` and the previous agent ID before sending.

A verified first-level implementer receives a task prefix in its delivered brief. It can append a stable slug and request a reader, code exploration or a small implementation in the same workspace. The helper cannot delegate. Use separate files for parallel edits.

Every delivered brief opens with the first nonblank line of the selected prompt. A reused reviewer sees the delta headline, and a reviewer starting a fresh context for a delta sees the full brief headline. Per-turn authorization and any resident turn instructions follow. Headlines longer than 120 characters are shortened with an ellipsis, with the complete line kept in the body. An explicit short `Project｜Action` headline appears once, even when the next line starts the body. The text following that line, including structured review or resident frames, stays intact.

Fixed role rules live in the launch system prompt. For Implementers, these
include the reporting policy. The routing journal records which agent was
created with the current fixed rules. When that evidence is missing or
no longer matches, the brief carries the full current guard, including the
Implementer reporting policy where applicable. Delegation scope and resident
turn permissions are evaluated for each send, including after recovery.
The launcher installs its fixed rules at the start of the system prompt.
For a profile that already includes managed rules, place their exact text
at the start, with one blank line between paragraphs and no heading,
quote, or code fence. The launcher also recognizes a trailing reporting
paragraph after plain profile prose. The role override and per-turn data
are carried through without scanning them for duplicate directives.
Proofs from older launch formats use the full per-turn guard.

Implementers work independently without routine progress, acknowledgements,
or reports of self-resolvable failures. Escalate only a needed decision or
authorization, or a real blocker, with evidence and a specific ask. Send one
final handoff with the result, verification evidence, and remaining gaps.
As a coordinator, follow up only when a new decision, requirement,
correction, or actionable evidence changes what the child should do next.
Explicit user instructions and required safety notifications still take precedence.

Requests from different implementers can overlap. Each implementer's own requests queue. The router saves only the changes from that dispatch under a short journal lock. Coordinator operations wait for in-flight helper dispatches. No new flags are required.

### Review changes

Ask the coordinator to dispatch a reviewer with a stable review frame. Keep the same task and frame on follow-up changes, even after pushing a new commit.

```sh
paseo-flow dispatch reviewer --workspace "$PASEO_WORKSPACE_ID" \
  --task feature-review --frame requirements-v1 \
  --prompt-file full-review.md --await-notify

paseo-flow dispatch reviewer --workspace "$PASEO_WORKSPACE_ID" \
  --task feature-review --frame requirements-v1 --delta 1 \
  --prompt-file changes.md --full-prompt-file full-review.md --await-notify
```

Follow the subscription steps for each request. Supply the original requirements and review range in the full brief so a replacement reviewer can start from scratch. Preview a delta first if the review must stay with a particular agent. For a cross-workspace review or implementation, specify the target workspace on the same daemon and keep the coordinator's own identity. Only a verified parentless root coordinator may dispatch or recover `reviewer`, `diff-review-agent`, `implementer`, `implementation-agent`, `fast-implementer`, `complex-implementer`, or `small-implementer` into a different active, non-background workspace. Inventory, labels, routing journal keys, quotas, subscriptions, and any first-level implementer's helper grant stay bound to the target workspace; a cross-workspace implementer may only delegate allowed helpers inside its own target workspace. Other roles (`advisor`, `plan-check-agent`, `reader`, `Explore`) and workspace operations (`doctor`, `attach`, `collab`) still require the live parent in the requested workspace. For `select-profile`, live parent workspace matching applies when `PASEO_AGENT_ID` or a UUID `--session` is supplied (a non-UUID `--session` alias without `PASEO_AGENT_ID` skips live parent verification).

### Recovery

Run `paseo-flow doctor --workspace "$PASEO_WORKSPACE_ID"` from the coordinator. For a verified unsent subscription checkpoint, repeat the original awaited command or use `recover` with the same role, workspace, task and brief. If delivery is uncertain, inspect the child and timeline first. Use `--confirmed-not-sent` only when you have evidence the original request never reached it. Clearing receipts can cause duplicate work.

Recovery and retries keep the original delivery behavior. Omit `--behavior` to inherit it, or pass the same `steer` or `queue` value. Checkpoints written before `--behavior` retain the old `queue` behavior.

If an unsent `subscribe` checkpoint is stuck because the child closed or
the subscription tool is unavailable, you can abandon that specific
checkpoint. Use the original request and the child ID returned by the
handoff. For the quick start above:

```sh
paseo-flow recover reader --workspace "$PASEO_WORKSPACE_ID" \
  --task docs-lookup --prompt-file "$brief" \
  --cancel-subscription "$CHILD_ID"
```

Cancellation clears the local unsent checkpoint. A newly created child
that never received its brief is excluded from future reuse in that frame.
If you cancel a follow-up, the worker that received the earlier brief
remains eligible. Cancellation does not archive the child, unsubscribe a
listener or deliver a message. It cannot clear an uncertain create or send.
Preview the next request before proceeding.

## Local data and compatibility

- The private journal under `~/.cache/paseo-flow` contains routing identities, profile metadata, usage snapshots and delivery receipts. Keep it local. Briefs are sent through Paseo to the configured provider and may appear in its history.
- Run only in a trusted local account. Processes with access to that account can modify router files and environment variables. Parent checks help prevent accidental misrouting. They do not isolate hostile processes.
- The transport uses the installed app's internal client and reads the local subscription database in read-only mode. App layout and database changes can break this integration. Remote daemons and other platforms have not been validated.
- Use one router per task. Independent installations with separate journals cannot deduplicate each other's deliveries.
- Equivalent `PASEO_HOME` paths share routing state. New work in the default home uses the implicit journal. Existing work in the explicit default journal keeps its receipts there. If a related older journal has an unclassified home, check its receipts and the actual delivery in Paseo before retrying. Flow preserves these journals for reconciliation.

## Reviewer and implementer collaboration

Main can opt two existing direct reports into a private collaboration. Use the
exact task keys and review frame from their completed dispatches. The keys can
differ because Main explicitly binds the two records to the same work. Both
agents must belong to Main and be live in the same workspace.

```sh
paseo-flow collab pair --workspace "$WORKSPACE" --session "$MAIN_UUID" \
  --task "$IMPLEMENTATION_KEY" --review-task "$REVIEW_KEY" --frame "$REVIEW_FRAME" \
  --implementer "$IMPLEMENTER_UUID" --reviewer "$REVIEWER_UUID"
```

Main should pair the agents as soon as both dispatches are acknowledged. After
completing the initial independent review, the reviewer checks once for a pair.
This command returns only the caller's unique verified active `pairId`. It
defaults to the agent's own `PASEO_AGENT_ID` when `--session` is omitted. If
there is no verified pair, use the original review handoff without polling.

```sh
paseo-flow collab status --workspace "$WORKSPACE"
```

Use the pair ID for direct messages. The first line of the prompt is the action
headline. A reviewer can send from stdin with `--prompt-file -`.

```sh
paseo-flow collab send --workspace "$WORKSPACE" --pair "$PAIR_ID" \
  --kind finding --issue validation-1 --request-id finding-1 --prompt-file - <<'EOF'
Validate the missing field before saving

The save path accepts a missing required field. Reject it at the input boundary
and send the focused regression result.
EOF
```

| Kind | Sender | Recipient | Issue |
| --- | --- | --- | --- |
| `finding` | Reviewer | Implementer | Required. Use the same ID for a follow-up. |
| `evidence` | Implementer | Reviewer | Required. Include the scoped fix and test results. |
| `resolved` | Reviewer | Implementer | Required. Closes the issue after evidence review. |
| `complete` | Reviewer | Main | Omit. Summarize acceptance evidence and remaining gaps after all findings are resolved. |
| `escalate` | Either participant | Main | Optional. Use an existing issue ID or escalate the whole pair. |

Each issue allows two fix rounds. A further finding on that issue goes to Main
as an escalation. Escalate disagreements or scope questions with a specific
decision request. Completion and escalation end the exchange. Reviewers remain
read-only, collaboration turns run without delegation, and Main retains formal
acceptance, review dispatch and Git delivery.

Send uses `--behavior steer` by default. Use `--behavior queue` or `--queue` to
queue the turn. Choose a unique request ID per message. To retry, reuse the ID
with the same sender, kind, issue, delivery behavior and prompt. Acknowledged
replays return `already-sent`. If delivery is uncertain, inspect the private
journal via explicit status and have Main reconcile the outcome in Paseo. Flow
blocks additional sends on that pair so a retry cannot duplicate a turn.

```sh
paseo-flow collab status --workspace "$WORKSPACE" --pair "$PAIR_ID"
paseo-flow collab close --workspace "$WORKSPACE" --session "$MAIN_UUID" --pair "$PAIR_ID"
```

Explicit status shows the issue states and delivery receipts without prompt
content. Only Main can revoke the pair, including when a participant becomes
stale. A fresh pair after revocation requires a fresh dispatch binding. Local
launchers get the same commands through `router.add_commands` and
`router.entry`. Use the same private routing journal and policy as the two
original dispatches.

While a pair is active, root dispatches (including `--prepare-notify` previews
and `--behavior queue`) targeting either participant binding (the implementer
task or the reviewer task and frame) are blocked before replacing the receipt,
using the locked routing journals across default home aliases. Exact idempotent
replays of an already-acknowledged dispatch, unrelated tasks, separate review
frames, recovery, cancellation and `--confirmed-not-sent` reconciliation remain
available. Formal follow-up dispatches such as `--delta` resume after
completion, escalation or revocation.

### Batched review protocol (`review-batch-v1`)

A pair can opt into batched review on its first independent `finding` by
omitting `--issue` and piping a UTF-8 body whose exact first line is
`review-batch-v1`, followed by a strict JSON object:

```sh
paseo-flow collab send --workspace "$WORKSPACE" --pair "$PAIR_ID" \
  --kind finding --request-id batch-finding-1 --prompt-file - <<'EOF'
review-batch-v1
{"snapshot":"0123456789abcdef0123456789abcdef01234567","items":[{"id":"R1","text":"Validate missing field"},{"id":"G1","text":"Handle empty input"}]}
EOF
```

- Supported batch kinds (always without `--issue`): `finding` (reviewer to
  implementer), `evidence` (implementer to reviewer) and `complete` (reviewer
  to Main). `resolved` is not used in batch mode. Ordinary `escalate` remains
  available with an optional known `--issue` ID or pair-wide without `--issue`.
- Validation is strict: exact `review-batch-v1` first line, UTF-8 JSON object
  within 65536 bytes, up to 64 items total, nonempty `text` up to 4000
  characters without NUL bytes, short token IDs, 40- or 64-character lowercase
  hex `snapshot`, no duplicate JSON keys, no `NaN`/`Infinity`, no duplicate or
  overlapping IDs, no empty lists and no missing or unknown fields.
- Mode is fixed on the first finding: batch pairs reject single-issue messages
  and plain `complete`, and legacy pairs reject `review-batch-v1` payloads.
- Flow:
  1. Initial `finding`: reviewer sends all defects with snapshot `S0`. Each ID
     starts at `awaiting-evidence`, round 1.
  2. `evidence`: implementer fixes all pending IDs together and sends one
     message with a new snapshot (`S1`, distinct from prior finding snapshots)
     and the exact pending ID set.
  3. `complete`: reviewer rechecks the entire integrated tree at `S1` and sends
     explicit resolution text for every tracked ID (including previously
     resolved IDs) on the exact reviewed evidence snapshot. Zero `resolved`
     wakes are sent to the implementer.
  4. Round-2 correction `finding`: reviewer sends only still-failing IDs in
     `items` on the exact reviewed evidence snapshot and accounts for all other
     previously pending IDs in optional `"resolved":[{"id":"...","text":"..."}]`.
     The union of `items` and `resolved` must exactly equal previous pending
     IDs. Resolved IDs close at round 1 without waking the implementer; failing
     IDs advance to round 2.
  5. Round cap and scope changes: a second unsuccessful fix round on any issue
     escalates the batch to Main. Do not reset IDs or quietly drop newly
     discovered defects; mismatched ID sets are rejected and should use
     `escalate`.
- Explicit status adds `mode` and `batch` metadata (phase, snapshots and pending
  IDs) plus per-event `mode`, `snapshot`, `issues` and optional
  `resolvedIssues` ID lists. Raw item text and fingerprints are never stored in
  the journal or returned by status.

## Adapter-scoped read lookups

The default CLI keeps its existing roles and collaboration commands. A policy
adapter can make additional depth-two roles turn-bound through `turn_bound_roles`
and `subdelegation_roles`. The coordinator uses `--await-notify --behavior queue`
for each first-level brief, including warm reuse. `deliveryStatus: queued`
records admission only. `grantVerification: on-consumption` indicates that the
worker's scoped `--await-notify --grant` command must verify actual delivery.
The local client checks the exact message ID, source and confirmation in the
latest canonical peer-message row of the worker's current turn. A later input,
a later dispatch receipt, an unverifiable history, or expiry blocks the grant.
The verifier reads the projected timeline again after fetching the live agent
snapshot. It requires the same input and timeline epoch and checks the
participant and turn in the final timeline response. A peer steer can leave
both the active turn ID and user-message timestamp unchanged. Unrelated tool
output leaves the input proof intact.
Dispatch a fresh authorized brief for grants issued without a correlated
message ID by an older release.

Adapters with an existing resident policy can opt into one-shot resident read
lookups through `lookup_scope_fn`. The coordinator binds the exact scope,
workspace, task and two first-level identities. The resident receives a
separate queued invitation and must claim the question under the verified new
turn before retrieving evidence. Main can open the binding after the dispatch
admission. Admission does not unlock the question. The response carries evidence within the
existing task scope. The journal records delivery uncertainty before sending,
and a fresh root authorization is required for another lookup. While a lookup
is active, ordinary resident deliveries may queue but cannot steer into the
isolated read turn. A confirmed queue receipt for the same resident preserves
the read binding while its original turn is current. An immediate delivery
or a changed turn invalidates that binding, including status inspection of
that read turn. The launcher carries the absolute deadline into the local
Paseo client for guarded creates, prompt sends, and each model or thinking
change. The client rechecks it after connecting and immediately before each
RPC. Paseo does not receive the deadline and may finish an accepted RPC or
deliver an accepted queued prompt after the deadline. Consumption remains
subject to verification and expiry. The input check observes history through
the daemon's final timeline read. The daemon can accept later input between
that read and a subsequent mutation. The router never polls or resends to
convert admission into delivery.

## Using the core from a local launcher

The CLI uses a built-in policy. A separate Python launcher can reuse its
router and supply a policy explicitly. The CLI does not discover executable
plugins in a working directory. Keep trusted adapter code and personal
settings outside this checkout.

For example, this adds an alternate default profile for the reader role
without changing the built-in policy.

```python
from dataclasses import replace
from paseo_flow.router import DEFAULT_POLICY

routes = {**DEFAULT_POLICY.routes, "reader": ("Research", "Reader")}
policy = replace(DEFAULT_POLICY, routes=routes)
```

Use the same policy to register routing commands and to run them. Prefer
`routes.json` for a simple name change. The Python interface is intended
for integrations that also need custom role prompts, a resident worker
shared by several roles, or additional commands. Treat hooks as trusted
code with the permissions of the launcher.

`Policy.split_guard_fn(role, review, *, workspace, task, caller, delegated, delegable)`
returns a `tuple[str, str]` with the fixed rules and the per-turn guard.
Keep the fixed text stable for a role and review mode. Put all turn grants,
permission switches, workspace and task scope, and agent identity in the
per-turn text. At launch, `caller` is `None` and `delegable` is `False`.
On delivery, `caller` is the verified target agent ID. The core adds the
Implementer reporting policy. When supplied, the existing `turn_guard_fn`
still renders previews. An adapter with only `turn_guard_fn` keeps its
callback output in every delivered turn. `ResidentPolicy.turn_prompt`
continues to supply resident-specific instructions on every delivery.

To keep existing workers, preserve the launcher's cache directory, label
names, task normalization, role prompt text and profile names. Use the same
caller and workspace. Preview follow-ups and check worker IDs before
sending anything. For a new independent integration use a separate cache
and label namespace. Do not copy pending markers into another journal.

## Development

```sh
python -m unittest discover -s tests
```

The tests use simulated Paseo responses and local files. They do not require a provider account. See [LICENSE](LICENSE) for the MIT terms.
