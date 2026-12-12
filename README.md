# Agentic Harness

Run ready backlog items through development agents. A work item access agent chooses ready work using the project's provider and dependencies. Development agents update their own items; a separate merge agent checks and integrates finished work. Before selection, the access agent reconciles committed waiting checkpoints into the published backlog without merging unfinished product changes. Newer human decisions and delivered completion take precedence over stale branch records; conflicts remain undispatched and are reported.

The scope is [the draft functional specification](docs/functional-spec.md). Its [design overview](docs/functional-spec.md#how-a-change-reaches-the-shared-branch) shows the delivery roles and scheduling modes. The runtime supports its sixteen use cases: dispatch, bounded retries, waiting, pause/resume, user-action outcomes, parallel backlog and epic delivery, defect recording, integration, interrupted-work recovery, and explicit human decisions on pending requests.

## Run

Requires Python 3.12+ and macOS or Linux. Install with `uv sync`.

Create a configuration using absolute executable paths:

```yaml
project: /absolute/path/to/project
state: /absolute/path/to/harness-state
access:
  - /absolute/path/to/agentic-harness/.venv/bin/python
  - -m
  - backlog_harness.codex
  - --model
  - gpt-6-luna
  - --effort
  - high
development:
  - /absolute/path/to/agentic-harness/.venv/bin/python
  - -m
  - backlog_harness.codex
merge:
  - /absolute/path/to/agentic-harness/.venv/bin/python
  - -m
  - backlog_harness.codex
scheduling:
  capacity: 2
  timeout: 3600
  poll_interval: 10
  merge_interval: 60
  merge_timeout: 3600
  heartbeat_interval: 10
  blocked_interval: 900
  unblock_timeout: 3600
access_timeout: 120
decision_timeout: 120
log_level: INFO
thread_cleanup:
  enabled: true
  interval: 60
  completed_age: 300
```

Use a model available to your Codex account. The bundled adapter uses the official `openai-codex` Python SDK and its matching local app-server runtime. It reuses Codex authentication and the configured sandbox; permission escalation is denied for these unattended invocations. Optional arguments are `--model`, `--effort`, `--codex-bin`, and `--auto-compact-token-limit`. The compaction threshold accepts a positive token count and defaults to 65000; set it per command to compare compaction frequency and cost across trials. The optional runtime path selects a specific installed Codex app-server executable through the SDK; otherwise the SDK uses its bundled runtime. An explicit model preserves both selections for every assignment. Without an explicit model, item-authoring assignments retain the default of `gpt-6.3-astra` with high effort. Role instructions are supplied through the SDK's `developer_instructions` parameter and assignments through its turn input. Agents use project instructions and provider/delivery skills for backlog and integration conventions. There is no context-file or shell-wrapper requirement.

```sh
uv run agentic-harness --config config.yaml
uv run agentic-harness --config config.yaml --epic release-folder
```

The human user can type `pause` or `resume` followed by Enter. Pausing stops new dispatch and lets current attempts finish. Ctrl-C exits and reaps spawned processes. Backlog processing keeps polling; epic processing ends when the access agent confirms all epic items are delivered, then drains existing outside work and the final merge check.

All harness activities and agent output appear on the console, in `activities.jsonl`, and as OTLP JSON log entries in `otel.jsonl`. Per-invocation folders retain the request, result, and raw output. No collector or dashboard is required.

Mechanical Codex thread cleanup runs at startup and every minute while the
harness runs, including while delivery is paused. It archives unarchived chats
whose working directory matches `project` or a worktree under `project/.worktrees`,
whose latest turn completed,
failed, or was interrupted more than 5 minutes ago, and which have no newer activity.
It re-reads each chat before archiving. Active, empty, and undated turns are kept.
Chats in Codex's built-in Pinned section are kept, including when pinned between
the two reads. The section ID comes from the desktop integration and is checked
in SDK thread metadata; when that metadata is unavailable, cleanup uses the
activity checks alone. With the default polling interval, eligible chats are
normally archived between five and six minutes after their last activity.
Chats in other directories are outside this scope.
Archiving does not delete chats or change work-item status. Failed runs retain their
error evidence in archived chats and harness logs. No agent or model is used.

Backlog and Merge prompts also ask agents to self-archive their own chat when done,
using the runtime archive tool when available. The structured result is still required;
an unavailable or failed archive tool leaves cleanup to the periodic pass.

Set `thread_cleanup.enabled: false` to disable cleanup. `interval` and
`completed_age` are seconds. Set `log_level: DEBUG` for check, skip, and archive-attempt
details; successful archives and pass summaries are INFO, and failures are ERROR.
The selected minimum level applies to the console and both log files.
Configuration changes take effect on the next harness start.

Run one cleanup pass without starting delivery or merge agents:

```sh
uv run agentic-harness --config config.yaml --cleanup-once
```

The command respects the off switch and exits nonzero if a cleanup operation fails.

After each pass, cleanup sends the desktop's `thread-archived` notification for
the project's persisted archives, including archives from earlier runs. This
invalidates stale sidebar entries without resuming chats or starting agents.
The desktop integration uses its internal, versioned local IPC interface
(`$CODEX_HOME/ipc/ipc.sock`, default `~/.codex/ipc/ipc.sock`), not a public SDK API.
It checks same-user ownership and bounds notification work to five seconds.
An unavailable or incompatible app produces `thread_archive_ui_sync_failed`;
persisted archives remain valid, and the next cleanup pass retries notifications.
`thread_archive_ui_notifications_sent` records dispatched notifications at DEBUG;
it is not an acknowledgment that the sidebar finished rendering. App updates can
require this isolated integration to be updated.

## Skip empty selection calls

Configure the optional [Work Item Provider protocol](docs/work-item-provider-protocol.md)
to count eligible Ready work without starting an agent. A zero count skips selection;
a positive count still asks the access agent to choose and validate work. Read
errors defer selection. Without an implementation configured, selection remains
agent-based.

```yaml
work_item_provider:
  type: file
  command: [/absolute/path/to/python, /absolute/path/to/provider-ready-count.py]
  layout: status-field
  paths: [backlog/feature-backlog, backlog/defect-backlog]
```

The file command must use the provider’s eligibility calculation, including
prerequisites; it returns only `{"ready_count": N}`. Choose only existing active
queues. Status-folder layouts use `layout: status-folders`
and `paths: [backlog/ready]`. GitHub label-based queues use `type: github`, an explicit
`repository: owner/repository`, and `ready_label: 'Status: Ready'`. See the protocol
for scope, exclusions, timeout, and format limits. Merge and epic-completion checks
retain their separate behavior.

## Deprioritized work and technical failures

Holding records an explicit user decision to deprioritize work. In either scheduling mode a nontransient failure or exhausted retry allowance goes to User Action Required with one specific question and the record of previous attempts. The access agent preserves the candidate and verifies the published question.

## Wait for dependencies

`Waiting` means an item can proceed once its valid prerequisites finish. `Blocked`
means a concrete problem needs help. Provider agents record exact dependency IDs
and move dependency-only Ready or legacy Blocked records to Waiting. Missing
references, cycles, and prerequisites needing intervention remain Blocked.

After publishing each Completed item, the merge agent rechecks Waiting dependents.
It promotes an item to Ready only when **all** prerequisites are authoritatively
Completed and other readiness conditions hold. A successful worker or pending
merge does not qualify. Dependency lookup includes other queues, epics and
completed archives. Human decisions and active assignments remain protected.

In default scheduling the merge pass also reconciles dependency states at startup and on its
regular interval, even with zero Ready items or no merges. This catches completions
published elsewhere and missed updates after restart. The scheduler wakes after a
merge pass to pick up newly Ready work. Lifecycle transactions and readback remain
agent/provider responsibilities; the harness does not parse dependency graphs.
Workers can report `waiting` or `blocked` after publishing the lifecycle checkpoint;
these outcomes release capacity without retries or a transition to Holding.
Status-folder providers use their Waiting folder (`backlog/waiting` by default);
status-field and hosted providers use their configured lifecycle convention.

## Check blocked items

The harness checks each directly Blocked item by ID. GitHub supplies the IDs in a paginated issue list. A file tracker that supplies only a count uses one read-only lookup to identify the items after a positive count. An agent-only tracker lists them directly. Unfinished writes and refused preparations remain eligible for a check after the count reaches zero.

The recovery agent recommends a status and supplies any missing information. The harness publishes the handoff. Runnable work goes to Ready, an item waiting on an unfinished prerequisite goes to Queued, a saved candidate goes to Awaiting Review, and a decision goes to User Action Required with a question. A technical obstacle stays with recovery. The named blocker path has a durable limit of four passes per item. See the [recovery progress guarantee](docs/functional-spec.md#recovery-progress-guarantee) for the bound and how to resume after repair. The developer performs the proposed work.

The default `scheduling.blocked_interval` is 900 seconds. A worker reporting a blocker wakes the default scheduler. `scheduling.unblock_timeout` bounds each recovery turn and defaults to 3600 seconds. Pausing stops new recovery calls. Restarting resumes unfinished handoffs and preserves the attempt count. Recovery respects the selected epic, active assignments and pending retries. Other items can start while a blocker is being checked. [Recovery rules and exceptions](docs/functional-spec.md#uc-016-recheck-blocked-work)

File observer commands must accept `action: blocked_count` and return only
`{"blocked_count": N}`. Existing Ready requests stay unchanged. For status-field
layouts, Blocked counts use `paths`; status-folders default to `backlog/blocked`.
Set `work_item_provider.blocked_paths` to override the Blocked scope. GitHub
configuration must add an explicit `blocked_label`, such as `'Status: Blocked'`.
An older Ready-only command or missing label produces `blocked_count_failed` and
leaves normal delivery running. See the [provider protocol](docs/work-item-provider-protocol.md).

## Submit a human decision

```sh
uv run agentic-harness --config config.yaml --decision decision.json
```

The request binds the human decision to the exact observed question, candidate and provider revision. The configured provider agent owns validation and persistence. A live upgraded runner using the same configuration/state directory is required for shared provider serialization; older runners are refused. See [decision request and result schemas](docs/operator-guide.md#human-decision-command). Submission alone never means the item was updated. Queue/start events report progress; `decision_timeout` bounds queue and provider work together (120 seconds by default). Retain the unchanged saved submission when recovering a timeout.

## Agent interface and verification

[Operator and agent protocol](docs/operator-guide.md) describes custom commands and role boundaries. `AgentAdapter.run` accepts ordinary Python instructions, request data, output schema, working directory, and an activity callback; it returns a result dictionary. Only `codex.py` imports the Codex SDK. Another backend implements that contract and calls `adapter.execute`; select its entry point in the role command configuration without changing the scheduler. [Verification](docs/verification.md) maps each use case to its tests.

```sh
uv run pytest -q
uv run ruff check src tests
uv run ruff format --check src tests
```

Repository pytest runs select this checkout’s source for both imports and child processes, even with an interpreter installed in another checkout. Existing additional source paths are retained for paired-repository tests.

Integration tests build a separate disposable Git project and exercise actual subprocesses, filesystem work items, worktrees, and merges. They do not run paid models or modify this repository's backlog.

The configured tracker supplies eligible items and publishes recovery changes. Developers and reviewers handle delivery. The project dashboard presents pending questions for the user to answer. Earlier plans and evidence are retained only in [the historical archive](docs/archive/previous-workflow/README.md).

### Dispatch on changed evidence

For a file provider whose observer supports the `dispatch_events` action, set
`evidence_dispatch: true`. The foreground controller polls that observer using
the configured project, queue paths, epic and exclusions. Each row contains an
operation, one target and a stable evidence revision. The controller requests
only the named target and records that row in `dispatch-receipts.sqlite3` under
the configured state directory before starting a role. Repeated observations,
including after restart, skip completed operations except a due assessment of a still-observed blocker. A successful delivery queues one
integration check. A waiting, blocked, or user-action-required delivery queues a lifecycle
handoff for its owner. Empty polls start no agent.

The dev-methodology observer uses effective Ready eligibility and ignores
activity notes when identifying changes to a ready item. A new or materially changed blocker gets a recovery assessment. If the observer continues to report the same cause, it waits until its retry is due. A declined preparation goes to recovery when the same Ready version is still offered. A blocked item's
owner can also publish a new immutable evidence reference in the top-level
`Recovery Evidence` field. For an independently prepared integration handoff,
publish the approved candidate reference in `Integration Evidence` on its
Running or Awaiting Review item. Human decisions use the existing decision
command. The assigned role revalidates the referenced evidence and permissions.

A development role can return `checkpoint` with a new full commit ID and the
remaining action. The controller checks the assigned branch tip and resumes the
same worktree. Only success queues product integration. An explicitly nontransient development failure
requests scoped recovery so independently actionable work can continue.

An operation recorded as `started` means the outcome may be unknown. On restart the
controller requests scoped reconciliation for interrupted admissions. Interrupted merges
remain pending for the merge role, which checks the saved invocation, candidate, target
history and current provider state before completing remaining work. Verified landed work
must not be replayed. A receipt becomes finished only when a merge outcome is reported. Keep the scheduling database across restarts. Provider read failures can be
retried without launching a model.


### Item budgets for paid Codex launches

Paid named work requires `spending_admissions: true` and the existing
`spending_gate` path setting. For paid work the path locates the budget directory.
The launcher reads `item-budget-current.json` in that directory and does not use a
lease file. The methodology monitor owns the ledger and verifies each canonical
item approval and lifetime accounting. Its observation must be at most 60 seconds
old and still match the exact canonical item revision.

Under the shared admission lock, the launcher checks the approved cap, measured
spend, hold state and prior receipt coverage. It saves a receipt before starting
the backend. Missing or unreliable accounting, incomplete receipts and exhausted
items block later launches. A held invocation can finish within its existing
execution timeout. An observed crossing can exceed the approved cap because the
admission does not reserve an amount for a request.

The controller surfaces missing approvals as provider User Action Required
decisions. Other accounting holds require explicit review before resumption.
Deterministic answer and feedback saves remain available. Retain the current checkpoints, any legacy
`spending-ledger.json` and the `spending-admissions` directory across restarts.
After explicit review, run `--recheck-recovery ITEM` to release a budget intervention.
The next launch still checks the current budget record and receipt coverage. Resolve any
`spending-failure.json` diagnostic before clearing it.

The legacy window gate remains available for configured non-Codex commands. Its
authorization file uses version 2 and renewable timestamps. That watchdog can
stop an invocation when its window expires. Paid Codex launches use the direct
item budget check and a deadline-only supervisor.
