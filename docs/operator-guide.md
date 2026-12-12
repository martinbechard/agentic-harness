# Operator and agent protocol

## Ownership

The harness controls agent capacity, dispatch, time limits, two automatic retries per item, pause/resume, and merge invocation timing. Agents own provider details and delivery conventions. Only one merge invocation runs at a time; development and provider agents may operate while it runs.

The work item access agent selects ready items with satisfied dependencies, prioritizing the selected epic. A second query can fill unused capacity with items outside the epic. It prepares the worktree and branch and returns their identities. It must respect the active-item exclusions and consult known workspaces so unpublished filesystem status changes do not cause duplicate dispatch. Selection itself does not mark an item running. Before returning selections, it publishes proven newer committed waiting checkpoints through the provider's main-side lifecycle transaction, even when the product is not ready to merge. This includes pending questions and recorded blocker reason, owner, next action and waiting time. It compares history against newer human decisions and delivered completion, preserves unrelated files and index state, excludes ambiguous assignments, verifies published readback, and does not write duplicate updates on unchanged scans. Existing assigned worktrees must be discovered through provider records after a restart, not solely the harness's in-memory workspace list.

The development agent marks its item running, delivers it, and records its own status and delivery information. A user-action outcome means the question or action is already recorded in the item and its status is **User Action required**. The harness does not collect answers. Once the provider reports the item ready again, ordinary dispatch applies.

Four records answer different recovery questions. The file provider owns the current lifecycle, decision and primary item locator. `worker-owners.sqlite3` owns runtime liveness and exclusive item/workspace reservation. Git owns the registered worktree, branch, HEAD and preserved dirty bytes. Dispatch receipts record controller intent and uncertainty; they do not override the other three authorities. A branch-side Running entry cannot prove that a worker is alive.

If access preparation explicitly refuses a current Ready assignment, the controller can resume it without another model preparation only when `observe_recovery` returns a verified registered assignment for that exact Ready revision. The controller rechecks worker ownership before the provider read and again before dispatch. It also rechecks the Git worktree, symbolic branch, HEAD and item identity. Pause, capacity, pending writes, reconciliation, active items and reserved workspaces still block admission. The final worker reservation remains the atomic item/workspace guard. If another launcher wins that reservation, this controller starts no process and writes no recovery update.

The discovering agent records defects through the provider. The development agent fixes blocking defects. New defect records are created in the current worktree and normally published with delivery. Waiting lifecycle checkpoints use the access-agent reconciliation described above; other provider-specific early publication belongs to the filesystem-provider specification.

The merge agent identifies eligible work according to the project's convention, prepares integration with the latest target branch, runs required tests on the combined result, merges passing work, and updates the item. A successful development outcome triggers a check, not an assumption that a PR exists. Default scheduling also runs a scan at startup and periodically. In file observer mode, a successful delivery or observed integration handoff starts a check for one item. See the [design and trigger table](functional-spec.md#how-a-change-reaches-the-shared-branch). The merge agent reconciles competing attempts' work item information even when Git merges cleanly. When an accepted packet delivers several named items, the merge agent verifies each item against the landed artifacts and its acceptance criteria. It closes each proven delivery and preserves genuine open decisions, remaining scope and other active assignments.

## Optional ready-count check

The [Work Item Provider protocol](work-item-provider-protocol.md) can suppress
empty ready-selection invocations through `work_item_provider` configuration.
The file and GitHub label implementations return only a count; agents retain
selection and lifecycle authority. With no implementation configured, the existing
agent flow remains available. A configured provider failure defers selection.

## Commands

Configure each role as a nonempty argument array. Commands execute without a shell. Project and state paths may be absolute or relative to the configuration file. Other relative command arguments are interpreted in the agent's working directory; use absolute paths for scripts and executables.

Each invocation receives:

- `HARNESS_REQUEST`: an absolute path to a JSON request.
- `HARNESS_RESULT`: an absolute path where it must write its JSON result before exiting.
- Current directory: the project for ready/epic/merge queries; the assigned worktree for development and item-specific status/failure/hold operations.

Write results atomically. A result is accepted only after the process has stopped. Stdout and stderr are activity output, never parsed as the authoritative result. Results must be JSON objects no larger than 1 MiB.

The bundled `python -m backlog_harness.codex` entry point implements `AgentAdapter` using the official Codex Python SDK. Optional arguments are `--model` and `--effort`. The SDK starts its matching app server, inherits existing authentication and the configured sandbox, and receives role instructions through `thread_start(developer_instructions=...)`. The assignment and output schema are passed to `thread.turn`. Permission escalation uses `ApprovalMode.deny_all`; the adapter does not bypass the sandbox. SDK notifications stream to stdout and therefore enter the existing console, activity, and OTEL logs. Only a completed turn with a JSON object publishes a result.

`adapter.py` owns the backend-neutral contract, role instructions, schemas, and atomic result publication. Its `AgentAdapter.run(instructions, request, schema, cwd, emit)` contract uses Python strings, dictionaries, and paths; SDK types stay within `codex.py`. Another backend implements that contract and invokes `execute(adapter)` from its entry point. Change the configured role command to switch implementations. Backend processes must remain in the invocation process group so timeout and exit cleanup can reap them. Custom commands can also implement the file protocol directly.

The former `--executable`, `--profile`, and `--context-file` adapter flags are removed. Use the SDK adapter directly; deployment-specific wrapper scripts are not part of this interface.

## Requests and results

All requests contain `role`: `access`, `development`, or `merge`. Item identities have this shape:

```json
{"id":"item-1","worktree":"/absolute/path/to/worktree","branch":"feature/item-1"}
```

| Access action | Request fields | Required result |
| --- | --- | --- |
| `ready` | `limit`, `epic` (string or null), `outside`, `excluded`, `workspaces`, `instruction` | `{"items":[...]}` |
| `blocked_count` | `epic`, `excluded`, `instruction` | `{"blocked_count":0}` (nonnegative integer) |
| `assess_recovery` | `target_item`, `observation`, `evidence`, `previous_assessment`, `instruction` | `{"next_status":"Keep","work_item_update":{"instructions":"Recheck the assigned branch after the writer releases it."}}` |
| `blocked_items` | Epic and excluded item IDs | Scoped blockers with ID, title and current revision |
| `observe_recovery` | Target item, expected proposal and update ID when confirming a write | State, title, record and scheduling revisions, unfinished prerequisites. After a write, confirm the handoff and whether this update still owns the current revision |
| `apply_recovery` | Target item, observed revision, proposal and update ID | Stored state, short detail and whether the revision was stale |
| `reconcile` | `target_item`, `evidence`, `instruction` | A recovery status and concrete `detail` for the affected item |
| `status` | `item` | `{"status":"running"}` or another provider-normalized status |
| `failure` | `item`, `reason` | `{"transient":true}` after recording the failure |
| `escalate` | `item`, `reason`, `instruction` | Confirmed `user_action_required` with the question, or `superseded` with the newer disposition. A failed publication returns `failed` and detail. |
| `hold` | `item`, recorded deprioritization reason and authority | `{"updated":true}` after moving it to holding |
| `epic_complete` | `epic` | `{"complete":true}` only after all epic items are delivered |

`ready` returns at most `limit` items, without duplicate IDs or shared active worktrees. With no epic it searches the whole backlog. With an epic, `outside=false` searches that epic and `outside=true` searches the rest of the backlog. `workspaces` lists previously returned item/worktree/branch identities so the access agent can inspect unpublished updates. Provider agents must distinguish those updates from subsequent human changes back to ready.

Development requests contain `item` and `instruction`. Merge requests contain `instruction`. In file observer mode, targeted merge and unblock requests also carry `target_item` and `evidence`, and ready selection names the requested item. Both return:

```json
{"status":"success","transient":false,"detail":"Work delivered or integration checked"}
```

Set `compact_development` to true to use focused prompts for fresh assignments. A single-item selection can carry its bounded access assessment into the next development request. The current item and recorded decisions remain authoritative. Checkpoints, registered resumes and interrupted work retain their recovery instructions.

When a development request includes `allow_checkpoint: true`, the developer may return `checkpoint` with the full new branch-tip commit ID, a space, and the remaining action in `detail`. The ordinary statuses are `success`, `failed`, `user_action_required`, `waiting`, and `blocked`. Development agents report `waiting` or `blocked` only after publishing and reading back the corresponding lifecycle checkpoint without unfinished product changes. These outcomes release the worker without retries or Holding; the merge/recovery passes reconsider the item. `transient` and `detail` are optional for custom commands; defaults are false and empty text. The Codex structured schema requires all three. A nonzero exit cannot claim success. Missing results leave the delivery outcome unknown; malformed results are failures.

## Failure and process handling

A development timeout kills and reaps the process group before recording the failure and deciding whether to retry. Explicit failed outcomes use the development agent's transient classification. Unknown failures use the access agent's classification. Nontransient failures and exhausted retries require a published question in User Action Required. Holding records the user's decision to deprioritize work. An uncertain escalation is reread before retry. The assignment remains protected during publication.

When a process stops without an outcome, the access agent checks the item in its worktree. If it remains running, the replacement receives the same worktree and branch, an interruption notice, and instructions to assess existing work first. It may resume or discard only the interrupted attempt's work and restart, preserving unrelated work. These automatic replacement attempts share the two-retry budget.

Monitoring is independent of provider calls, so slow backlog queries do not extend development timeouts. Access and merge commands also have configurable timeouts. Default scheduling reports merge failures and can try again on its next scan. File observer mode queues a state check for the affected item. In both modes, the two-retry delivery policy applies to work items, not merge scans.

Pause prevents dispatch, including retry/recovery dispatch; it does not cancel current attempts or merge checks. Recovery tracks processes launched during the current foreground run. File observer mode retains pending handoffs across a controller restart and reconciles interrupted assignments using their saved branch and worktree. Ctrl-C reaps all child process groups; worktree changes remain on disk.

## Activity output

The controller atomically replaces `heartbeat.json` with its latest status. Heartbeats never enter console output, the activity log or telemetry. Operational events go to the console, `activities.jsonl` and the local OTLP export `otel.jsonl`. Each JSONL file is capped at 8 MiB and keeps roughly its newest half at rollover. Agent diagnostics keep up to 1 MiB per invocation for the most recent 32 invocations and any still writing. Structured assignments, decisions and results are retained separately. The Codex adapter emits bounded progress messages, usage and completion, and drops token deltas and tool transcripts. For unattended runs redirect console output to the null device or a size-limited system logger.


## Monitoring events

`scheduling.heartbeat_interval` defaults to 10 seconds and must be positive and finite. The supervising `Harness.run` task emits a heartbeat immediately and at that interval while it observes scheduling and merge execution. Provider/merge I/O runs in supervised tasks, so quiet agents and slow asynchronous calls do not suppress heartbeats. A blocked event loop or stopped supervisor cannot emit them. This reports monitoring liveness, not proof that an agent is making progress.

Heartbeats use the existing writer: `activities.jsonl` contains `timeUnixNano` and `run`, and the console and OTEL carry the same event fields. `monitoring_status` is `paused`, `active` (delivery assignments exist), or `idle` (no delivery assignments). An idle monitor can still have an access or merge invocation running. `active_items` lists assigned items, including those awaiting provider updates; an invocation can be null before launch. `active_invocations` lists currently running child invocations, with `invocation`, `role`, `item` (null for non-item operations), and `pid`.

Example activity-log record (timestamp and identities illustrative):

```json
{"timeUnixNano":"1790980000000000000","event":"heartbeat","run":"run-123","monitoring_status":"active","interval_seconds":10,"active_items":[{"item":"item-1","invocation":"dev-456"}],"active_invocations":[{"invocation":"dev-456","role":"development","item":"item-1","pid":12345}]}
```

Dashboard recommendation: mark a run's monitoring overdue after three heartbeat intervals (30 seconds by default), measured from the last heartbeat's timestamp. Paused and idle runs still require heartbeats. Allow for log-ingestion delay; overdue monitoring does not establish that an agent died. A run that emitted `shutdown_started` is stopping; `shutdown_completed` confirms cleanup finished. These events carry `reason`: `completed`, `cancelled` (including operator cancellation), or `error`. No further heartbeats are emitted after shutdown starts. If cleanup hangs, report incomplete shutdown rather than an unexplained heartbeat loss.

| Event | Fields beyond run/timestamp | Meaning |
| --- | --- | --- |
| `development_timeout` | `invocation`, `role=development`, `item`, `timeout_seconds`, `outcome=unknown` | Delivery deadline elapsed; emitted before killing the invocation or asking the provider to record failure. |
| `agent_exited` | `invocation`, `role`, `item`, `pid`, `exit_code`, `stop_requested` | Child has stopped; emitted once after process/output cleanup. `stop_requested=true` means the harness requested termination while it was live. A zero exit code alone does not mean delivery succeeded. |
| `agent_result` | `invocation`, `role`, `item`, `pid`, `result_state` | Result examination returned `missing`, `invalid` (unreadable/malformed/non-object/oversized), or `reported` (JSON object, subject to role validation). Cancelled result examination need not emit this event. |
| `agent_group_stopped` | `invocation`, `role`, `item`, `pid`, `reason` | Group signal sent for `stop_requested` or post-exit `cleanup`; routine cleanup is not an unexpected death. |
| `interrupted` | `invocation`, `role=development`, `item`, `reason=process_stopped_without_result` | No delivery result was returned and the provider confirms the item remains running; existing recovery policy applies. |
| `outcome` | `invocation`, `role=development`, `item`, `status` | Validated delivery outcome. A reported failed result remains distinct from a missing result. |

Example timeout event fields:

```json
{"event":"development_timeout","invocation":"dev-456","role":"development","item":"item-1","timeout_seconds":3600,"outcome":"unknown"}
```


## Human decision command

Run `agentic-harness --config CONFIG --decision REQUEST.json`. This mode is mutually exclusive with `--epic` and never starts a dispatcher, development agent, or merge agent. The same configuration and state directory as the live upgraded runner are required. The command invokes only its configured access/provider agent.

Request example:

```json
{
  "project": "/absolute/project",
  "item_id": "item-1",
  "workspace": "/absolute/project/.worktrees/item-1",
  "observed": {
    "locator": "backlog/user-action-required/item-1.md",
    "revision": "opaque-provider-revision",
    "question": "Do you approve candidate abc123 for integration?",
    "candidate": "abc123"
  },
  "decision": {"kind": "allow", "answer": null}
}
```

Required fields are exact; extra fields are rejected. `project` must match the configuration. `workspace` is the existing authoritative source workspace, including a current unpublished worktree handoff where appropriate. `locator` is the provider record reference. For filesystem observations, revision is SHA256 of locator UTF-8 bytes, a NUL byte, and exact file bytes—the dashboard's observation convention, not a Git commit. Other providers use their opaque revision. Question and candidate are exact observed values; candidate is null when the pending request names none.

`decision.kind` is `allow`, `cancel`, or `answer`. Allow/cancel require `answer:null`. Answer requires exact nonempty selected/free-text text. Allow accepts a single affirmative path, including resuming a check after a requested manual prerequisite. For example, clicking Allow on an unlock prompt authorizes the browser-access recheck. The worker measures whether access is available. An ambiguous implementation choice or missing input requires an explicit answer. Cancel means cancel the item, not dismiss the dialog. Approval covers only the named pending request/candidate, never unrelated work or automatic merging.

The harness derives `decision_id` as SHA256 of the canonical complete submission (normalized project/workspace paths, sorted JSON keys, UTF-8, compact separators). Repeating the exact submission retains that identity. The provider must store the identity, complete decision and resolution in durable item history and check it before reapplying. Lost responses are retried with the unchanged observation/decision; a confirmed prior decision returns `already_applied`. A revision mismatch alone does not discard the human decision. The agent uses focused provider history to establish whether only an unrelated note or no-op scan changed. If question, candidate, scope/conditions, alternatives and pending resolution are unchanged, it retains the original submission/revision/decision ID, validates the latest revision for its conditional write, and preserves intervening history. A changed decision-relevant field or unverifiable comparison is rejected; approval is never broadened. An intervening published handoff still requires an authoritative source observation.

A historical resolution of the same exact request without this new decision ID returns `already_resolved`. It does not append a new decision or silently repair status. The result describes the existing resolution and identifies any stale User Action Required status that needs provider reconciliation. Its decision ID correlates the incoming submission; it does not assert that ID was stored historically. A prior approval or answer does not satisfy Cancel item; that explicit cancellation is evaluated separately.

All activity goes to the existing console/JSONL/OTEL writer. The caller consumes the final stdout JSONL event with `event:decision_result`; intermediate output and successful process creation are not persistence acknowledgements. Example (usual run/timestamp metadata omitted):

```json
{
  "event": "decision_result",
  "project": "/absolute/project",
  "status": "applied",
  "decision_id": "sha256-of-submission",
  "item_id": "item-1",
  "persisted": true,
  "resolution": "approved",
  "state": "Ready",
  "revision": "revision-after-readback",
  "workspace": "/absolute/project/.worktrees/item-1",
  "locator": "backlog/ready/item-1.md",
  "detail": "Decision verified in persisted item history"
}
```

Exit 0 means `applied` or `already_applied`, with `persisted:true` and resolution `approved`, `cancelled`, or `answered` matching the submitted decision. State, revision and source reflect the provider's actual readback. Exit 3 means either `rejected`, `persisted:false`, `resolution:none`, or `already_resolved`, `persisted:true` referring solely to the historical resolution. For `already_resolved`, `resolution` is the actual prior approved/cancelled/answered value, current state/revision are returned, and detail identifies the evidence/reconciliation need. It is not acknowledgement of a newly applied submission and must be displayed distinctly. Exit 1 means `unknown`, `persisted:null`: an explicit provider report of incomplete publication, exception, timeout, lost result, or inconsistent acknowledgement prevents confirmation, and a write may already have happened. Exit 2 is a malformed request/configuration error before provider launch. Interruption without a final result must also be treated as unknown by the caller.

### Provider serialization and upgrade prerequisite

The runner holds `provider-coordination.lock` for its lifetime. A decision command requires an actively held compatible lease for the same project; a stale file, stopped runner, wrong project, or older runner does not qualify. A named access invocation takes an exclusive item lock and shared access to `provider.lock`. Other items can proceed concurrently. A backlog-wide invocation takes exclusive access to `provider.lock`. Lock waits yield asynchronously, so monitoring heartbeats continue. Locks release on completion, cancellation, or process exit. A second upgraded runner cannot take the same lease.

This is local cooperative serialization, not a distributed provider lock. The operator must retain sole runner ownership and use the same state directory; an unrelated runner configured elsewhere cannot be detected by this lease. Development/merge agents and external writers may update records directly. The provider therefore must validate the observed revision and use its native conditional-update/transaction safeguards. If it cannot establish safe mutation, it must reject. The harness does not implement filesystem/GitHub transactions or parse work-item Markdown.

Upgrade the sole runner at a safe point before enabling dashboard actions. The older runner cannot acquire this lease and decision submissions remain rejected during that period. The dashboard owns HTTP authentication, binding the observed item from its server-side snapshot, and presenting explicit human actions. No real approvals or cancellations are used in the synthetic verification suite.


### Decision progress and deadline

`decision_timeout` is a positive finite number of seconds, default 120. It bounds queue waiting plus provider-agent work for each decision, independently of ordinary `access_timeout`. On expiry an active provider invocation is killed/reaped before the final result. Time spent completing cleanup may extend observed wall-clock duration. Ordinary backlog operations retain their existing timeout.

Events use the existing logging metadata (`run`, and `timeUnixNano` in activity logs):

- `provider_waiting`: emitted and flushed before waiting on either provider lock; fields `action`, `timeout_seconds`, and for decisions `decision_id` and `item`.
- `provider_started`: emitted once the access child starts; the same correlation fields plus `invocation`, `role:access`, and `pid`.
- `provider_timeout`: decision budget expired, with correlation fields and `phase:waiting` or `phase:running`.

A waiting timeout returns rejected/persisted=false because no provider agent was launched. An execution timeout returns unknown/persisted=null because the agent may have written before its acknowledgement was lost. Both preserve the original submission/decision identity for recovery; do not ask the human to reapprove it or silently replace its observed revision. The dashboard owns saved-request recovery, and the command does not automatically retry decisions.

Provider instructions limit this to one item and focused history. They prohibit repeated repository-wide discovery, delivery testing, and unrelated work. Configured claim-free SOLO exceptions must be honored: the agent uses permitted native conditional transactions and latest-revision checks, and cannot invent a requirement for an explicitly disabled claim helper. An actual inability to protect the transaction remains a concrete rejection reason.


### Publishing filesystem decisions before dispatch

For a Git-backed filesystem provider, a changed working file is insufficient. The decision agent must commit only the owned work-item changes, including any state-folder move, and verify the committed original decision ID and exact answer/approval before returning `applied` or `already_applied`. Unrelated staged and unstaged changes must remain untouched. A partial write followed by publication failure is unconfirmed (`unknown`); retrying the identical saved submission completes publication without adding another decision.

Ready selection must reconcile that published decision into the exact assigned worktree and branch before returning the item. It preserves candidate commits, local delivery history and unrelated edits, then reads back the decision ID, answer/approval and resolved question. Incomplete publication or conflicting item state prevents selection. Development reads the reconciled record before starting and honors the existing answer. These are provider-agent responsibilities; the harness does not implement Git transactions or select a provider's reconciliation strategy.

## Periodic blocked recovery

File observer mode assesses each new or changed blocker once and passes the previous outcome to subsequent assessments of the same cause. Other due items can be assessed while the first awaits its retry. Developer slots remain available throughout.

Default scheduling uses GitHub’s paginated issues or a read-only access inventory to identify each blocker. For a legacy file count command, a positive count triggers the inventory. The runner assesses only due items, with active assignments and pending retries excluded. Pause stops new assessments. Each named recovery has its own timeout. An interrupted assessment is reaped, and the runner rechecks the tracker before another write. The developer retry budget is separate.

With a configured file recovery command, a valid unfinished prerequisite routes directly to Queued. For other blockers the agent reads the item and selects an exit. A runnable workspace repair goes to Ready. After two assessment reservations, the runner reports the technical obstacle and waits for a scheduled recheck before reassessing. A verified answer goes directly to preparation. A user decision requires a specific outstanding choice. All named recovery actions share the [four-pass limit](functional-spec.md#recovery-progress-guarantee), including failed reads and replay of partial writes. When recovery is parked, inspect the last obstacle and repair it. Run `agentic-harness --config CONFIG --recheck-recovery ITEM` to allow the next poll. A response of `rearmed: false` means the item had no parked recovery. The recovery agent sets `work_item_update` to null when the record already gives the next assignee enough information. If work remains and instructions are missing, it tells the assigned developer what to do and how to verify the result. The harness validates the revision and publishes the change. For the supported review and user-question fields, see [Recheck blocked work](functional-spec.md#uc-016-recheck-blocked-work).

With provider-managed recovery, the runner sends the recommendation and observed revision to a separate access invocation for conditional publication. A fresh read verifies the resulting state. A false acknowledgement consumes an attempt. In either mode, the assigned developer performs the proposed work.

`blocked_count` reports count and epic. `blocked_count_failed` reports read,
validation or timeout errors at ERROR. `unblock_started` reports a positive trigger;
`provider_started` identifies the actual invocation after lock acquisition.
`dispatch_result` records the named transition after readback. `unblock_error` reports invocation failures/timeouts at ERROR.
All use the normal console, JSONL and OTEL writer.

## Dependency waiting

Provider agents use Waiting for valid unfinished prerequisites and Blocked for
problems needing help. Waiting is excluded from Ready selection and Blocked counts.
The merge assignment includes dependency-state reconciliation on every pass,
including empty passes, and immediately after each published Completed item.
Only completion of all prerequisites permits promotion to Ready. Worker success,
pending merge, cancellation, or missing evidence does not satisfy a dependency.
The scheduler wakes after merge-agent termination to observe published promotions.
See [the provider protocol](work-item-provider-protocol.md#waiting-lifecycle) for
provider conventions and external-provider compatibility limits.

For projects that enable human acceptance after delivery, configure the file
provider’s delivery_action_command with the argument list for its mutation
command. The command reads a JSON object with action set to delivery_action and
the complete submission on standard input. It returns a JSON object containing
the delivery_action result. Supply this setting to both the controller and the
decision CLI. The existing read-only observer command remains independently configured.

Run the decision CLI with --decision-capabilities and the same --config as the
controller to check support. A delivery-actions-v1 request can proceed when the
CLI and the live controller both advertise that protocol. The CLI checks the
live lease again under the exclusive provider lock before starting the command.
Accept, request changes, and create follow-up bind to the observed source revision
and a unique operation ID. Retry the saved submission after an uncertain result.


## Delivery context and evidence reuse

Checkpoint handoffs use at most 16 entries per list and 8 KiB overall. Entries are nonempty single lines of at most 480 characters. Both evidence-list entries and outcome evidence identify literal repository-relative regular files committed at the checkpoint revision. Explanations belong in completed/remaining or in the referenced file; empty lists represent absent entries. The output schema constrains entry shape, and runtime validation independently verifies committed files before accepting progress.

Targeted merge requests include the runtime state directory and existing request, result and output paths when the evidence identifies a local invocation. The merge agent checks the saved item and candidate binding before reusing evidence. These paths avoid runtime-directory discovery; they do not establish acceptance.

Access assignments keep reads scoped to the requested provider operation and its authority.
Development and merge assignments load applicable guidance once and inspect source ranges
needed for their next decision. Ordinary command output is bounded to 2,000 tokens;
long test logs stay on disk with summaries and failures returned to the agent. Required
source and skill reads remain complete, using additional ranges when necessary.
Independent reviewers and verifiers start without inherited conversation history. Their
handoff names the requirements, base and candidate revisions, changed paths, relevant
commands and evidence. They independently inspect that evidence. Review and test results
are reused only while their candidate, inputs and requirements match; integration-sensitive
and deployed checks remain required. An interrupted merge reconciles saved receipts with
target history before repeating work that may already have landed.
On restart, an interrupted merge remains pending for that merge role instead of becoming
a finished receipt after an access-only assessment. Legacy interrupted receipts with no
reported result and an exact matching interruption record are recovered the same way;
reported successes and failures are preserved. A successful verified result settles the
original receipt once.
Before launching that merge agent, the controller reads the authoritative item state.
Already delivered, accepted, abandoned or superseded items settle their stale receipt
without a model call. A failed state read keeps the merge retryable after the normal
poll interval, including across restart, without launching a model or claiming closure.
Unrelated work is protected through scoped writes and staging plus relevant Git checks.
Live runtime logs and monitoring records are not frozen acceptance inputs; agents avoid
whole-workspace hashing and investigate unrelated changes only when they overlap their
operation or indicate an accidental modification. Candidate, evidence and deployed
artifact checks remain required.

The Codex adapter also enforces a 2,000-token retained tool-output budget and requests
history compaction at 65,000 tokens for all agent threads, including scheduling, recovery,
and ephemeral access scans. These are local
thread settings, not changes to the user's global configuration or model context window.
Compaction does not waive an acceptance gate: agents retain evidence references and verify
required inputs. Complete logs remain on disk for targeted inspection. Measure total usage
including compaction and descendant reviewers when assessing a delivery's consumption.
The settings use Codex's documented [configuration interface](https://developers.openai.com/codex/config-reference/).

Named delivery assignments read shared provider rules and the requested operation, rather
than treating inventory, archive and unrelated recovery procedures as startup tasks.
Chat archiving belongs to the harness's existing mechanical cleanup loop; delivery and
access agents return their result without discovering or calling chat-archive tools.

For screenshot-backed delivery, keep the original accepted evidence commit pinned across
upstream integration. Validate that original handoff, then compare retained requirements,
fix paths and evidence against the resolved candidate and run affected integrated/deployed
checks. A resolved merge commit is not a replacement evidence commit. Recapture is needed
for a changed visual requirement that cannot otherwise be established, not simply because
upstream changes make the resolved candidate differ from the original handoff.
