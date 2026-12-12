# Agentic Harness Functional Specification

Status: Draft, built item by item with Martin's approval. Only decisions recorded here define the scope of this draft; existing plans are background material.

## How a change reaches the shared branch

The **backlog** is the ordered list of work. The **work item tracker** stores it, for example in GitHub Issues or this project’s Markdown files. The access agent checks eligibility and prepares the assigned branch and worktree. Developers can work on independent items in parallel. One integrator (the configured `merge` role) owns product integration for this harness run. Two changes can each pass on their own branch and still fail together. The integrator checks each candidate against the target as it stands when that candidate comes up for merge.

Every responsibility in this design names its owner. The harness schedules work and owns recovery. The assigned developer delivers the change on its branch. The integrator verifies the combined change and publishes completion. The user owns a specific request only while the item is in Needs your action. When the harness delegates a recovery step to an agent, the harness still owns the blocker.

```mermaid
flowchart LR
    A[Access agent prepares an eligible item] --> D[Developer works on its branch]
    D -->|Finished candidate| I[Integrator checks candidate against current target]
    I -->|Required checks pass| M[Merge and publish completion]
    M --> W[Recheck dependent items]
    W -->|All prerequisites met| A
    D -->|Verified partial commit in file observer mode| D
```

The two scheduling modes share these roles. The difference is what starts an invocation.

| Trigger | Default scheduling | File observer with `evidence_dispatch: true` |
| --- | --- | --- |
| Identify ready work | Ask the access agent, optionally after a positive backlog count. | Poll the observer without a model. Ask the access agent to revalidate and prepare the named ready item. |
| Check for a merge | At startup, after a successful delivery, and periodically, ask the integrator to scan for eligible candidates. | Successful delivery queues a check for that item. The observer can also report a candidate prepared outside this run. |
| Repair a missed dependency update | Each integration scan also checks dependencies across active queues. | After a merge, recheck direct dependents. The observer can report a missed completion for the access agent to reconcile on the affected item. |
| Recheck a blocker | On startup, worker blockage or the next scheduled check, identify current blockers and process each due item. | Assess one current blocker at a time. Reread the backlog after each assessment and immediately select the next due blocker, including while all developer slots are occupied. |

The [failure checks and recovery guide](design/failure-checks.md) lists what can stop each step, what the operator sees, and how work resumes. It covers interrupted preparation, worker and integration failures, human decisions, watchdog publication and dashboard read failures.

### Required behavior for reliable file-backlog dispatch

This section defines the target for the file backlog. The invocation table below describes the current implementation so operators can account for calls during migration.

1. **Start eligible work promptly.** A committed change that makes work Ready, an available slot, resume, or a capacity increase wakes the scheduler. Drain available slots before doing maintenance. Keep a periodic scan for missed notifications. Reading the board or opening a browser is unnecessary. A backlog-wide outage pauses new admissions and raises one service incident. A malformed but identifiable item affects only that item and the items that depend on it.
2. **Reserve before launching.** Reserve only if the item has no open assignment, even when a newer revision says Ready. In one conditional operation, reserve the item version and a slot and record the assignment identity. Competing schedulers must see the same winner. Save the intended workspace and branch before creating them. Use the assignment identity to find any existing worker on retry. Transition to Running when the worker starts. At handoff, confirm the previous writer has stopped or lost write access, then conditionally replace its identity on the saved assignment before the successor may write. Repeating an acknowledged handoff uses that same successor.
3. **Use program logic for routine file operations.** Eligibility, workspace preparation, status reads, saved-decision lookup, publication and retry accounting have explicit inputs and outcomes. Implement those operations directly for the file tracker. The ordinary path then needs a developer and an integrator. Ask an access agent only when a named ambiguity survives the local checks. Its call must name the outstanding question and have a deadline.
4. **Recover according to how far the operation got.** Keep the backlog content fingerprint, assignment identity and Git commit in distinct fields. A missing record alone cannot prove a worker never launched. Use the restart rules below. Recovery of one assignment cannot occupy another item's admission slot or hold a backlog-wide lock during agent I/O.
5. **Publish one result that every view can use.** Bind each write to its item version and operation identity. After a lost acknowledgement, read back the existing result before repeating the write. Derive the card, list, item detail and Activity entry from the same transition. Keep its previous state, new state, trigger, underlying cause, latest recovery attempt, time and next actor together. If the tracker cannot accept a write, retain the pending result durably and show publication as pending until readback succeeds.

| At restart or after a timeout | Required action |
| --- | --- |
| Reservation exists and the runner can prove launch never began | Release the stale reservation and recheck eligibility immediately. An eligible item returns to Ready. |
| Recorded writer is alive | Keep the assignment. If the provider missed the Running transition, publish it once against the expected revision and confirm by readback. Ordinary liveness checks are read-only. |
| Recorded writer has stopped | Read its saved result, pending publication and current item before deciding whether work remains. Preserve the workspace and edits. A continuation must pass ordinary admission. |
| Writer is unknown or observations conflict | Keep the assignment open across deadlines and restarts. Show “Execution unconfirmed” and the check the runtime owner must complete. Recheck through the owning runtime on new evidence or the normal interval. Other eligible items can run. |
| Worker stopped with a verified candidate | Resume from the saved commit or hand it to the integrator according to its recorded next step. Preserve uncommitted work when a candidate cannot be verified. |
| Merge or decision may already have succeeded | Verify the target or saved decision by identity. Finish the missing backlog update if the effect already occurred. A conflicting newer state requires an item-specific explanation. |
| The same operation still fails | Persist the retry count across controller restarts. Allow up to two automatic retries for a transient failure. On exhaustion or a permanent obstacle, record the failing operation, actual cause and next action. A genuine unanswered human decision goes to Needs your action. |

The existing deadline table applies to all temporary states. For new assignments the clock starts at durable state entry. Use first observation for legacy items lacking an entry time. A new heartbeat, process restart or description edit cannot extend a deadline. At expiry record one error keyed to that particular entry into the state. For an open development assignment, expiry wakes the worker check above. Only a confirmed obstacle enters blocker recovery. Before writing Blocked, compare the assignment and state again so a late successful transition wins. Keep retrying a pending publication independently of other items. A lost notification, a busy writer or a failed analytics collector must not erase the timer.

For a Git-backed file backlog, the running controller checks the checked-out branch once per second. A change wakes both Ready scheduling and Blocked recovery, including when all developer slots are occupied. The check reads local Git metadata and starts no agent. The normal periodic scan continues when Git metadata is unavailable or when the tracker changes without a Git commit. Each wake asks the tracker for current items, so repeated wakes cannot reserve the same revision twice.

### What starts an agent

The current implementation of a straightforward delivery in file observer mode uses three harness invocations: prepare the assignment, develop the change, and integrate the candidate. An invocation can contain several model turns, tools, or project-required reviews. Three invocations is not a token or model-request limit.

| Role or access action | Trigger and repeat cost |
| --- | --- |
| Access `ready` | Prepare the selected item and workspace. File observer mode asks for a named item once per eligible version. Default scheduling can ask on every poll with room, even on an empty queue when no deterministic count is configured. An epic can add a separate search outside its scope. |
| Development | Start the assigned worker. A verified partial commit can start another development invocation. A transient failure or interrupted attempt can start up to two replacement attempts under the retry policy. |
| Merge (integrator) | Check and integrate the candidate. File observer mode targets a delivery or observed handoff. Default scheduling also starts this agent at startup and periodically, even when a scan finds nothing. |
| Access `blocked_count` | The file tracker returns the count and named blockers in one local read at startup and on later checks. Older file commands return only a count. Zero triggers no recovery agent. GitHub and agent-only trackers list named items directly. |
| Access `assess_recovery` | The tracker reads a directly blocked item, an invalid prerequisite, or a declined Ready revision. One read-only agent recommends its next status and supplies any missing handoff information. After repeated failures the runner defers a check before another assessment. A verified answered file assignment can bypass assessment. Assessment holds no tracker write lock. The harness applies the recommendation against the observed revision, so newer instructions or a human decision take precedence. Dependents waiting on the same prerequisite stay Queued. |
| Access `assess_reconciliation` | At baseline, lifecycle reconciliation asks one read-only agent when deterministic dependency, published-detail, or saved-proposal checks cannot settle the named item. Under the continuation contract below, an exact bound answer uses conditional publication and readback with zero assessment calls. The harness can also publish verified follow-ups locally. An unchanged fingerprint starts no assessment agent. |
| Access `blocked_items` | An agent-only tracker supplies one read-only inventory. A positive file count triggers the same inventory when the configured command returns only a count. GitHub uses its issue API. Return the ID, title and revision of every scoped blocker. |
| Access `observe_recovery` | Read one named item when its tracker lacks an executable recovery command. After a provider-managed update, read back the status and confirm the handoff needed for that status, including any requested additions. |
| Access `apply_recovery` | In provider-managed mode, publish only the selected status and supplied additions at the observed revision. A stale recommendation triggers a reread. |
| Access `status` | When the worker exits without a result, read its state before deciding whether to resume it. A file tracker that supports item status answers directly. A tracker without that operation uses the access agent. |
| Access `failure` | Record a failed attempt and classify it when needed. Recording can still invoke the agent when the worker supplied a transient classification. File observer mode sends an explicit permanent failure directly to reconciliation. |
| Access `escalate` | Publish the failure, attempts and one answerable question when a failure is nontransient or its retry allowance runs out. Confirm the open question by an independent tracker read. A configured file recovery command performs this read locally. Other trackers use one read-only access call. |
| Access `hold` | Record the user's explicit decision to defer work because its priority fell. |
| Access `reconcile` | Investigate an unreadable or conflicting outcome, an interrupted assignment, an unverified checkpoint, a failed integration, an exceptional failure handoff, or an observed discrepancy. Matching published Queued, Blocked and User Action Required outcomes settle with a local read. |
| Access `epic_complete` | With an epic configured, default scheduling checks completion on scheduling passes with room. File observer mode checks on an epic-completion observation when outstanding work permits it. |
| Access `decision` | A submitted dashboard or CLI decision starts an access agent call to apply or confirm it. Repeating a submission can call the access agent again to read back the original result. |

File observer polls, matching status reads, heartbeats and capacity updates do not themselves start agents. If a stopped worker’s status read or failure update fails or reaches its deadline, both scheduling modes retain a check for that item and free its development slot. The recovery pass checks the current item before another developer can start. An unavailable tracker delays confirmation for that item. Independent development and integration continue. An escalation retries the same question and checks for an existing or superseding decision before writing. Repeated failures of the same operation for the same item produce one error until that operation succeeds. The runner remembers open incidents across restarts and records failures on other items separately.

**Who waits for whom.** Access calls for different named items may overlap. Calls for the same item take turns across the runner and decision CLI. A backlog-wide access call requires exclusive access to the backlog because its target is unknown. The scheduling lock covers admission decisions only. The tracker still revalidates each write and the integrator still publishes one candidate at a time.

Any new harness-initiated agent call or change to its trigger, retries, or locking must update this table in the same change. The [operator guide](operator-guide.md#requests-and-results) defines the request and result fields.

### Continuation, deterministic recovery, and cost evidence

This section defines one continuation contract for development checkpoints, recovery decisions, follow-up publication, and operational usage. The contract keeps enough Evidence to resume useful work without reconstructing the complete conversation.

#### Implementation baseline at 797b24a

The file-observer implementation at commit 797b24a accepts a checkpoint when its result detail contains a full commit followed by one next action. The controller confirms that the commit differs from the launch base, matches the assigned branch tip, and has not been accepted before. The receipt stores only the next action. A continuation receives that action in a new development invocation. After a controller restart, the runner also reads the saved launch request and result. It uses the same launch base and branch-tip checks. See [checkpoint acceptance](../src/backlog_harness/engine.py) and [saved worker restoration](../src/backlog_harness/process.py).

The file Provider can identify a recorded human answer that is bound to an older question and assigned branch. Ordinary blocker recovery retains and re-offers the same Ready record without an assessment Agent. Assignment preparation receives the pending branch correction and applies the answer under its existing identity and readback checks. Lifecycle reconciliation has a separate path. It asks an assessment Agent unless a dependency result, existing detail, or saved proposal settles the observation. The Provider behavior is in `codex_backlog.assignment_answer` and `codex_backlog.recovery_update`. See [controller reconciliation](../src/backlog_harness/process.py).

Each Codex invocation emits its thread identity, token-usage updates, and harness invocation identity. The accepted checkpoint event contains the Work item, commit, and next action. It omits the producing invocation identity. The methodology adapter separately deduplicates native thread and child-thread token deltas. The controller does not yet join that measurement to the checkpoint or its verified progress.

The November 17 native response data shows that the high request average comes from accumulated thread context. The inspected period contains 9,332 responses with a mean of 99,862 input tokens and 3,572 fresh input tokens. The 335 initial responses average 32,806 input tokens. The 8,997 later responses average 102,359 input tokens.

One inspected notification thread has 96 responses. Its first response has 32,700 input tokens, and its maximum has 239,961. Later responses carry prior messages, tool results, loaded instructions, and delegated results. Seventeen Skill-related commands produced 403,185 tool-response characters. The other 77 tool responses contain 531,880 characters. These character counts identify large repeated material. They do not prove the exact token share caused by one Skill or file.

The inspected notification Work item used 59,028,848 tokens in the noon window. Development including delegates used 57,768,180 tokens, and item-linked access used 1,260,668. Root invocations used about 40.4 million. Browser children used about 8.3 million, and other children used about 10.3 million. A Skill-trimming change can reduce initial and repeated instruction context. Its saving remains unknown until a comparable run measures it.

#### Required continuation contract

A new checkpoint keeps the existing full-commit and next-action detail for compatibility. It can also carry a nullable structured handoff with these fields.

| Field | Content |
| --- | --- |
| `completed` | A bounded array of short completed findings. |
| `remaining` | A bounded array of open Work item IDs or short work descriptions. |
| `evidence` | A bounded array of committed repository-relative file references. |
| `outcomes` | A bounded array with `kind`, stable `id`, and one committed Evidence path. Allowed kinds are `occurrence_resolved`, `fix_verified`, and `handoff_accepted`. |

The next action remains one concrete action in the legacy detail. An outcome is a source-backed worker report. It does not grant lifecycle authority. An investigation can finish with zero accepted handoffs.

The controller must apply these rules.

- Accept a legacy checkpoint under the current commit, branch, launch-base, and duplicate checks.
- Limit structured handoff entries and their serialized size before persistence.
- Preserve the handoff through ordinary continuation and controller reattachment.
- Give the next invocation the structured handoff without copying the complete prior conversation.
- Reuse a prior Review only when the reviewed bytes, referenced revision, and Review requirements still match.
- Treat a moved branch tip, changed requirement, missing Evidence reference, or conflicting Work item as a new check.
- Identify verified progress through Evidence for a resolved occurrence, verified fix, or accepted handoff. Unsupported historical progress is unknown.

#### Required deterministic recovery

The Provider observation must include an exact bound answer when a recorded human decision resolves the assigned older question. If the item, question, branch, checkpoint, answer text, and answer conditions match, reconciliation uses the existing conditional publication and readback path. This path starts zero assessment Agent calls.

Current dirty work, a stale binding, conflicting answers, an unresolved question, or an unfinished prerequisite takes precedence over the bound answer. The harness preserves that Evidence and reports the specific unresolved condition. It does not infer a new human decision.

If independent findings exist only on an assigned file-provider branch and publication is the sole blocker, the harness can publish them before the delivery merge. The parent identifies the source branch, commit, item IDs and paths. The provider verifies those records, publishes missing items and clears the publication blocker in one revision-checked transaction. A conflicting record leaves the blocker visible. After publication the investigation proceeds through its own review and delivery checks. See UC-011 for team responsibilities.

#### Required usage and progress evidence

Every accepted checkpoint event includes the producing harness invocation ID. Reattached checkpoints retain that original identity. Usage accounting joins the invocation to the native deduplicated thread and child-thread measurements.

The checkpoint report includes these measurements.

- Count of measured model requests
- Fresh input tokens, calculated as input tokens minus cached input tokens
- Cached input tokens
- Output tokens
- Measurement coverage and each telemetry gap
- Child-thread coverage
- Counts of evidenced resolved occurrences, verified fixes, and accepted handoffs

The report deduplicates each outcome stable ID across later checkpoints before it calculates tokens per outcome. Aggregated counter deltas and incomplete telemetry remain identified as partial measurements. Missing token telemetry does not prevent scheduling. Historical progress without identifiable Evidence remains unknown.

#### Verification and live acceptance

Focused Tests cover legacy and structured checkpoints, moved tips, changed Review requirements, controller reattachment, exact-answer publication, follow-up publication, identity conflicts, independent dispatch, unchanged polls, and measurement gaps.

One bounded live dispatch verifies the deployed source identity, actual assigned work, checkpoint invocation binding, and native usage join. The operator ends the trial at the first substantive checkpoint, 20 minutes, or 10 measured model requests. The controller can enforce the stop when that control is implemented.

A good result has at least one evidenced resolved occurrence, verified fix, or accepted handoff. The trial uses the November 17 post-initial means as stop thresholds. Mean input after the initial response must not exceed 102,359 tokens. Mean fresh input after the initial response must not exceed 2,779 tokens. The same immutable Evidence or Skill content can be read again only when it changed or a named verification requires the read.

The operator stops the trial after an explicit usage-limit response, two unchanged dispatches, a repeated immutable read outside the allowed cases, broken ownership binding, incomplete usage coverage, or no evidenced outcome at the trial limit. A controller with the bounded-test control enforces the same conditions. An idle interval verifies startup only.

The usage-limit circuit breaker remains a separate delivery candidate. Its design owns cooldown, restart persistence, and one-probe admission after an explicit quota rejection.

### Work item states and the Ready count

**Ready counts distinct, unassigned items that can start when a development slot opens.** An item needs an authorized next step, satisfied prerequisites, and an available assignment. A full or paused runner changes when work starts. It does not change which items are Ready. Starting, running, held, and skipped items contribute zero. The Ready card, filter, and selection list use the same rule.

The dashboard displays the stored dependency state `Waiting` as **Queued**. The summary card and filter display `User Action Required` as **Needs action**. The summary describes the current work items. Count each item once. Running follows the runner’s confirmed assignments through worker handoffs and checkpoints. Access calls, integration calls, log entries and heartbeats do not each count as work items. A new heartbeat confirms the current assignments. If confirmation expires, show execution as unconfirmed. A submitted answer leaves Needs your action immediately and enters Ready only when the resulting item can start. The detail view can show temporary operations without counting them as extra work.

| State | Enter when | Leave when |
| --- | --- | --- |
| Ready | An authorized step can run and its prerequisites are complete. | Assignment begins, a prerequisite changes, or a blocker, decision or hold prevents starting. |
| Starting | The harness starts preparing the assignment. | The worker starts, or preparation identifies why work cannot start. |
| Running | A worker is executing the assignment. | It hands off a candidate, checkpoints a continuation, encounters a blocker, requests a decision, or fails. A continuation on the same assignment retains its slot. |
| Queued | The item is waiting for a prerequisite, including a blocked prerequisite anywhere in the chain. | All prerequisites complete and the item passes the Ready checks, or the item develops its own obstacle. |
| Blocked | An obstacle prevents progress. The harness alone owns recovery. Its recovery agent assesses prior attempts and the likelihood of a developer making progress. | Move to Ready for runnable work, Queued for an unfinished prerequisite, Awaiting Review for a saved candidate, or User Action Required for an unanswered user decision. Add only the information missing for that handoff. |
| User Action Required | The next step on this item requires a specific decision or action only the user can take. The harness publishes the request and changes the status together. | The user submits a decision. Show “Applying your answer” during processing. Use the resulting backlog state once confirmed. A rejected answer or a distinct open question can require action again. |
| Holding | The user explicitly deprioritized this item. Record the decision and when to revisit it. | An authorized release triggers a fresh eligibility check. |
| Stalled | An existing assignment has stopped making progress and needs investigation. | Resume the assignment, or record its actual blocker, failure or handoff. |
| Awaiting Review / integration | A candidate is ready for review or for the integrator. | Acceptance and integration publish completion. Requested changes return to development when actionable. |
| Failed | An attempt or item records a failure. | Apply the retry policy, record a blocker or a question for the user, or close the item under the project's rules. |
| Completed | The accepted change has landed and completion is published. | Reopen only for confirmed outstanding scope and reassess readiness. |
| Abandoned / Superseded | The item was cancelled or replaced. | An explicit reopening starts a new eligibility check. |

Classify each item by who owns its immediate next step. While an item is Blocked, the harness initiates recovery without waiting for the user to comment or click Retry. The recovery agent assesses the existing results. In the file runner, the harness applies its recommendation to the work item. The assigned developer carries out the plan and records the result. If recovery requires the user to decide, grant access or perform an external action, publish the specific request and move the item to Needs your action in the same update. After the user responds, clear that request and reassess the item. If a technical obstacle remains, it becomes Blocked. A retry button is an optional control and does not assign the work to the user. When a prerequisite needs a decision, only that prerequisite shows the request. Items waiting only on that prerequisite show Queued and identify it. The harness watches that prerequisite and reassesses the dependents when its status changes. Count each item once.

After a named file preparation refusal, resume the verified registered assignment if it is free. An occupied assignment waits for its current owner. An observation error defers the decision until the tracker can be read again. If no reusable assignment verifies, route the specific refusal through recovery. Use Queued for an unfinished prerequisite, including a blocked one, User Action Required for a question only the user can answer, and Blocked for an obstacle the harness owns. Until that update lands, the dashboard excludes the declined version from Ready. A changed handoff gets a fresh selection decision. Use the same current runner observation for the item, the Running count, and the temporary-state deadline. A healthy development assignment on an eligible work item takes precedence over its older dispatch record. Keep committed status history unchanged. If the assignment ended before the backlog caught up, show “Awaiting status update.” If a worker's liveness cannot be confirmed, show “Execution unconfirmed.”

### Temporary-state deadlines

The deployed file backlog watchdog checks every 15 seconds, even when the dashboard is closed or the runner stops. For a confirmed development success, the integration deadline starts at the recorded worker exit. A newer worker result starts a new integration deadline. For other temporary states it persists the first observation of each uninterrupted state. Restarting the watchdog or editing the description does not restart that clock.

| Temporary state | Deadline |
| --- | --- |
| Awaiting status update | 1 minute |
| Execution unconfirmed | 2 minutes |
| Starting, Applying your answer, Awaiting resumption, Stalled | 5 minutes |
| Awaiting Review, Awaiting integration | 1 hour |

On expiry, log one error per item and timeout episode. Confirm the same item revision and state under its write lock before publishing Blocked with the reason and next step. Retry publication on subsequent checks when a writer holds the lock. Healthy running work, intentional holds, unanswered questions, and the dependency queue have no temporary-state deadline. Recent progress shows the committed transition beside timestamped worker messages and opens the corresponding item.

For a named file backlog item, the runner gives preparation at most five minutes and a handoff check at most one minute. Each limit includes waiting to acquire the item and running the access agent. A shorter configured access timeout takes precedence. On timeout the runner stops its agent, releases the item and checks any work already saved. The watchdog can then publish an overdue state on its next pass.

### When a worker stops

The scheduler compares the worker’s reported outcome with the published work item. When both say Blocked, Queued, or User Action Required, it accepts that outcome with zero recovery-agent calls. The next event for that item is a blocker retry, a dependency update, or a user decision, respectively. A recovery assessment selects the next developer attempt or identifies the decision the user needs to make.

If the worker’s result is missing or disagrees with the published item, the scheduler first uses the saved assignment and backlog record to determine what happened. Only unresolved uncertainty warrants a recovery check. That check examines the affected item and protects it against duplicate assignment. While it runs, the scheduler continues assigning unrelated eligible work whenever capacity is available.

For example, a worker that reports a failed browser check and publishes Blocked has supplied a consistent result. A worker that disconnects during publication can leave the result uncertain. In either case an independent Ready item can start.

In file observer mode, the harness saves the operation, item and revision. The tracker must expose meaningful changes for the harness to discover them. A changed Ready revision gets a fresh admission decision.

After an orderly shutdown stops a developer, the controller can reuse the assigned workspace for the identical Ready revision. It checks that the recorded path is the root of the assigned Git worktree, the branch matches and no active or pending assignment owns it. A Running record on that branch records the earlier assignment. The worker-owner registry identifies live developers.

When preparation refuses an assignment, the controller can also ask the file provider to identify the registered worktree. It saves the verified binding before launch and rechecks it after restart, including when a crash interrupted reservation before the worker process ID was recorded. The developer receives the primary item locator and exact Ready revision and must preserve dirty work and outstanding decision, prerequisite, review, approval, integration and delivery gates.

If the provider observation fails or times out, the controller keeps the receipt for the next observation. An occupied workspace waits. If a successful observation cannot verify the assignment, local Git validation fails or a saved binding has changed, the controller preserves the workspace and routes the refusal or verification reason through bounded recovery under UC-016. Ordinary stopped-workspace exclusions discovered later in the scheduling cycle enter bounded recovery on the next observation.

After restart, the controller processes pending handoffs. A reattached developer’s checkpoint follows the ordinary continuation check against its starting commit and current branch tip. If the saved request does not identify the assignment and starting commit, or the checkout no longer matches the checkpoint, the controller requests reconciliation. When saved records leave a selection, development or integration outcome uncertain, an access agent inspects the recorded assignment or action. Interrupted reconciliation and epic checks become eligible again. Before resuming reconciliation, the controller checks whether the item has closed. See the [operator configuration](../README.md#dispatch-on-changed-evidence).

The [archived design](archive/previous-workflow/operator-guide.md) assigned candidate verification, merge and closure to the harness itself. In the current design the harness schedules the integrator. The integrator applies the project's acceptance and merge rules.

## Principles

### P-001: Agent-managed work item access

Today the access agent checks dependencies, human decisions and ownership before assigning work. Under the revised file-backlog design, the file tracker adapter owns these deterministic checks and conditional writes. The scheduler owns slot reservations. In default scheduling, a configured read-only tracker can count eligible Ready items first. Zero skips selection. A failed count defers selection until another poll. Without a built-in backlog count the access agent checks directly. In file observer mode the scheduler asks for changes and requests one named item at a time.

Both scheduling modes save the item ID and the successful developer invocation before releasing the assignment. The integrator takes that named handoff. While it is pending or running, selection excludes the item. A restart before integration resumes the same handoff. If the integrator had already started, the runner checks the published outcome before attempting another merge. In count-based scheduling the periodic integration scan can still discover candidates created outside the runner. A developer finishing wakes the named integration without requiring a second general scan. For the file tracker, the Ready count and the access agent both exclude a current successful developer handoff even after an integrator returns without publishing. The watchdog and dashboard use the same saved developer result and item update time. A new disposition or the integration deadline ends that wait.

The developer records progress and the delivery outcome on its assigned item. The integrator publishes completion after the candidate lands. The tracker defines how each role reads and updates its records. See the [work item tracker interface](work-item-provider-protocol.md).

### P-002: Explicit human interactions

The specification uses **human user** for the person operating the harness. Every interaction with that person explicitly names the human user and states what the harness displays or what input it receives. Agent-to-harness interactions name the agent involved.

The agent that discovers the need for a decision writes it: usually the developer during delivery, or the access agent during recovery. The same agent applies the effective communication and Simplified Technical English writing skills. This takes no additional agent call. Ask only when existing authority does not cover the next step.

The visible decision must stand on its own: ask one direct question, explain why the answer matters now, and say what each choice changes. Use an example from the work when two outcomes sound contradictory. For example, a developer who refuses an unauthorized pricing change has done the right thing; a test of that refusal should pass. Check that the options grant exactly the stated permission. A request for an explanation grants none.

Publishing agents preserve an open decision's identity and add missing explanation outside its bound question and choices. For file items, verify that the current disposition and folder agree; separate earlier states as history. Show the user whether an answer was applied and what happens next. Keep internal diagnostics in the operational record.

### P-003: Activity logging, console output, and telemetry

The harness writes events at or above the configured severity to the console, the activity log and a local OpenTelemetry JSON export. The default minimum is INFO. Liveness uses one replaceable current-status file containing active work, capacity and agent invocations. Heartbeats are excluded from activity history, console output and telemetry. The [operator guide](operator-guide.md#activity-output) specifies log retention limits.

### P-004: Filesystem work item updates use the current worktree

When using the file backlog, the access agent reads and writes work items in the current worktree. Product changes and their delivery records reach the primary branch through integration. A question, blocker or human decision can be published separately so the person or agent responsible can act before product delivery.

Before selecting work, the access agent reconciles committed waiting checkpoints with the
published backlog. It publishes an authorized lifecycle-only update through the tracker
without waiting for unfinished product acceptance or merging product changes. This is a
main-side tracker transaction, not routine cherry-picking. It preserves questions, recorded
blocker details, identities, candidates, history and newer human decisions. Historical branch
states must not undo delivered completion. Ambiguous evidence prevents unsafe selection and
is reported; unchanged scans do not add duplicate history. The published record is read back
before success is reported. The harness itself does not implement tracker transactions.

If the harness has meanwhile retried the item under P-005, the merging agent is responsible for resolving conflicting work item updates appropriately. Git may report a merge conflict; even if Git merges the text cleanly, the merging agent must reconcile incompatible status or delivery information from the separate attempts.

### P-005: Retry policy

Each delivery attempt has up to two automatic retries. The runner records each retry against the item before it can launch a replacement. Restarting the runner keeps the remaining allowance. A replacement after an interrupted process uses the same allowance. When a developer explicitly reports failure, its transient flag determines retry eligibility. For a timeout or execution error with unknown classification, the access agent classifies the failure.

Both scheduling modes use the same rule. Retry a transient failure while an attempt remains. For a nontransient failure or exhausted retries, the access agent publishes User Action Required on the authoritative item with the cause, prior attempts, and one specific question about the next direction. Preserve the candidate and confirm the published question before releasing the assignment. Holding requires a separate user decision that the work has become a lower priority.

A confirmed delivery or handoff to recovery, a prerequisite, review or the user ends the delivery retry allowance. A developer following a new plan or a user’s answer starts with two retries. A developer who publishes Blocked returns the item to the existing recovery episode. Its separate two-assessment limit continues. On exhaustion or a permanent failure, the runner saves the intended question publication before calling the access agent. If publication is interrupted, the runner resumes it by item ID even when the backlog reports zero blockers. It checks for an existing question or a newer disposition before writing. When the writer reports a question, a separate read must confirm its published state and open question before the runner clears the pending request. Other items can use the freed development slot while the tracker recovers.

### P-006: Separate test project with the same kind of backlog as the project

Development of the harness must use a test project separate from agentic-harness. When using GitHub work items, the test project needs its own GitHub repository. When using filesystem work items, it needs a complete filesystem work item management system that works across multiple worktrees.

## Supported use cases

### UC-001: Run the next ready work item

Precondition: A development slot is available. Selection follows the configured scheduling mode above.

1. The harness identifies the next ready work item through the work item access agent.
2. The harness dispatches the item to the development agent for delivery.
3. The development agent delivers the item and updates the work item directly, including its delivery information and current status.
4. The development agent reports its delivery outcome to the harness and becomes idle. An agent stopping does not, by itself, mean the item was delivered.

```mermaid
sequenceDiagram
    participant Harness
    participant Access as Work item access agent
    participant Dev as Development agent
    Note over Harness,Dev: Development agent is idle
    Harness->>Access: Retrieve the next ready work item
    Access-->>Harness: Ready work item
    Harness->>Dev: Deliver the work item
    Note over Dev: Deliver item and update work item directly
    Dev-->>Harness: Delivery outcome
    Note over Harness,Dev: Development agent is idle
```

In file observer mode a developer can return a partial commit and a concrete next action. The harness checks that the reported revision differs from the starting revision, matches the assigned branch tip and has not already been accepted for this item. It resumes development in the same worktree. When a worker has stopped and its checkpoint moved, its reported checkpoint cannot be verified, or its outcome disagrees with the tracker, the runner saves a check against that exact assignment. Further admissions for that item wait for the check, including after a restart. If the check cannot establish the outcome, preserve its error and reread the tracker. If the very same Ready revision is still offered, the runner sends it to bounded recovery with the result. A newly eligible revision follows ordinary admission. Successful delivery queues integration. A candidate recorded in the backlog can also trigger integration.

### UC-002: Development agent timeout

When the development time limit expires, the harness stops and reaps the process group, then checks whether the item already has a published handoff under UC-003. Without a confirmed handoff, it asks the access agent to classify the timeout. P-005 determines the next action. Any surviving candidate must still pass the usual integration checks.

### UC-003: Development agent exception or crash

A launch or execution error goes through failure classification and P-005. If the process exits without a result, read the published status from the tracker. A published Blocked item wakes recovery and keeps its remaining assessment allowance. Queued, User Action Required, Awaiting Review, Holding and closed items keep their existing disposition. The next dependency check, user decision or integration proceeds normally. The read alone cannot accept a candidate. If a local status command is unavailable, the access agent checks the authoritative item. An otherwise unexplained exit with a still-running assignment follows UC-013. Other unexplained exits go through failure classification. An explicit developer failure follows P-005 directly.

### UC-004: No work item is ready

Without a built-in backlog count, the access agent may return an empty selection. With a built-in backlog count, zero skips the access agent. In file observer mode an empty observation starts no agent. A blocker that remains present goes back into recovery. Previously queued handoffs can still run. Available slots stay idle until the next poll or scheduler wake-up. Waiting on one item leaves unrelated eligible items available.

### UC-005: Pause delivery

1. The human user requests a pause.
2. The harness stops new development assignments and retries. Default integration scans run independently. In file observer mode new integration and recovery handoffs wait for resume.
3. Already-running attempts continue under their existing timeouts.
4. The harness remains paused until the human user requests resumption.

```mermaid
sequenceDiagram
    actor User as Human user
    participant Harness
    participant Dev as Development agent
    User->>Harness: Pause delivery
    Note over Harness: Stop dispatching work items
    opt A development agent is running
        Note over Dev: Finish current attempt and update work item
        Dev-->>Harness: Delivery outcome
    end
    Note over Harness: Remain paused until human user requests resumption
```

### UC-006: Resume delivery

Precondition: The harness is paused.

1. The human user requests resumption.
2. The harness resumes dispatching work items.
3. The scheduler wakes, drains pending assignments up to capacity and checks for eligible work.

```mermaid
sequenceDiagram
    actor User as Human user
    participant Harness
    User->>Harness: Resume delivery
    Note over Harness: Resume dispatching work items
    Note over Harness: Use available slots for pending assignments, then check eligibility
```

### UC-007: Request human user input or action

Same as UC-001, but replace step 3 with the following:

3. The development agent needs information or an action from the human user to continue delivery. It records the question or required action in the work item and moves the item to **User Action required**.

The developer reports the outcome and releases its slot. In file observer mode it can checkpoint independent authorized work. The unanswered question continues to gate the work that depends on it. The human user can answer through UC-015.

### UC-008: Process ready work items concurrently

1. The human user starts processing the backlog without selecting an epic.
2. The scheduler checks for eligible work across the backlog using the configured scheduling mode. The access agent prepares each selected assignment.
3. The harness dispatches those items to available development agents, allowing independent items to run concurrently.
4. Each development agent delivers its item, updates the work item, and reports its outcome.
5. As agents become idle, the harness repeats steps 2–4 to retrieve and dispatch further ready items across the backlog.
6. When no items are ready, idle agents wait and the harness checks again after the configured polling interval.

The human user can set development capacity from one to eight through a control request for the current run and scheduling revision. Lowering capacity lets active work drain. Raising it makes slots available. The accepted capacity survives a restart. The single integration slot is independent.

#### Admission during a pause, capacity change or slow workspace check

Both modes must account for every assignment that preparation has already made. If a pause or lower capacity prevents launch, retain the prepared item, revision, branch and workspace in the existing durable handoff mechanism. Resume, a free slot and controller startup all run the same admission check. Confirm the current provider state and writer before dispatch. Adopt a matching live worker, launch a confirmed eligible unstarted assignment once, or preserve a changed or uncertain handoff for item-specific reconciliation. A newer decision takes precedence. Recovery must also inspect provider-side effects if the controller stopped before saving the preparation response.

In file observer mode, a refused preparation can require a slower check of a registered workspace. Check a given item and revision at most once concurrently. Other eligible items and due integration or recovery handoffs proceed while it is outstanding. Coalesce repeated wakes, use the existing provider deadline and polling interval, and check the current revision, ownership and capacity again before launch. Keep synchronous Git or filesystem waits off the controller event loop.

These requirements address two gaps in the reviewed controller. Default scheduling can discard a prepared result during a pause or capacity reduction. File observer scheduling can wait for every registered-assignment lookup before admitting unrelated work. The [failure guide](design/failure-checks.md#admission-under-contention) gives reproductions and acceptance checks.

Items waiting only for valid unfinished prerequisites use **Queued**, distinct from **Blocked** items needing intervention. Missing dependency references and cycles require repair. A blocked prerequisite keeps its direct and indirect dependents Queued. Recovery runs on the blocked prerequisite. Queued items become Ready only after all prerequisites are authoritatively Completed and other readiness conditions hold. The timeout, exception, and user-action variations in UC-002, UC-003, and UC-007 apply to each dispatched item.

```mermaid
flowchart TD
    A[Human user starts backlog processing] --> B[Scheduler checks eligibility in configured mode]
    B --> C{Ready items available?}
    C -->|Yes| D[Access agent prepares assignments and harness dispatches]
    D --> E[Agents deliver concurrently, update items, and report outcomes]
    E -->|As agents become idle| B
    C -->|No| F[Wait for scheduler wake-up or next poll]
    F --> B
```

### UC-009: Deliver an epic in dependency order

The human user selects an epic when starting the harness. Readiness still requires satisfied dependencies, including prerequisites outside the epic. In default scheduling the access agent checks whether the epic is complete when the scheduler has capacity. In file observer mode the observer must supply a changed `epic_check` event. The scheduler checks it when development, integration and targeted recovery are idle. The access agent confirms completion. If the completion check fails or the controller stops during the check, retry the same observation at the next eligible poll. Report a continuing read failure once and keep scheduling other work.

### UC-010: Use spare agent capacity for work outside the epic

The intended priority is to use spare capacity outside the epic after its ready work has been assigned. Each scheduling cycle checks the epic first, then checks outside it if capacity remains. Default selection can fill multiple slots in one request. File observer scheduling reserves one free slot per named preparation and prepares independent items concurrently. An item enters Starting when preparation begins. The Activity pane shows the item and time of the change. Outside work already running can finish. Only epic items determine the epic's completion status.

### UC-011: Record a problem discovered during delivery

Precondition: An agent is working on an item dispatched by the harness.

1. The investigator records the finding, supporting evidence and a link to each independent follow-up item. This completes the investigator’s responsibility for those follow-ups.
2. The team is responsible for the resulting work. The harness publishes file-backed items and dispatches an agent when each item is eligible. A Ready item may have no assignee until dispatch.
3. The investigation can finish as soon as its own acceptance criteria are met. If a finding actually prevents that, record the specific prerequisite on the investigation. A link showing where a finding came from creates no dependency.

### UC-012: Integrate completed work

1. The harness starts one integration invocation using the trigger for its scheduling mode. Developers may continue working on independent assignments.
2. In default scheduling, the integrator identifies eligible committed candidates using the project's conventions. In file observer mode it verifies the named item's assignment, review and approval and handles only that candidate.
3. The integrator pins the candidate revision, prepares it against the current target and runs the required checks on the combined result. It resolves conflicting delivery records from separate attempts, including conflicts in meaning that Git can merge cleanly.
4. After the candidate lands, verify each work item explicitly delivered in the accepted packet against its own scope, checks and landed artifacts. Publish completion for verified deliveries. Preserve unresolved decisions, remaining scope and active ownership. Recheck direct dependents of completed items against their prerequisites and readiness conditions.
5. The scheduler wakes to observe newly eligible work. A failed integration in file observer mode queues a check of the affected item's state. In default scheduling a later integration scan can revisit the candidate.

### UC-013: Recover an interrupted work item after its agent process stops

Precondition: During this run, a tracked developer has stopped without a delivery result.

1. The harness detects that a development agent's process has stopped.
2. Through the work item access agent, the harness checks the associated work item and finds that it is still marked as running.
3. If a retry remains, the harness assigns the work item to another development agent in the same worktree and branch used by the stopped agent.
4. The harness tells the replacement agent that the work was previously started but interrupted, and instructs it to begin by evaluating the current situation.
5. The replacement agent evaluates the existing work and work item state, then continues delivery from that state and updates the work item.
6. The replacement agent reports its delivery outcome to the harness and becomes idle.

```mermaid
sequenceDiagram
    participant Harness
    participant Access as Work item access agent
    participant Dev as Replacement development agent
    Note over Harness: Tracked agent process has stopped
    Harness->>Access: Check associated work item
    Access-->>Harness: Work item still marked as running
    alt Retry available
        Harness->>Dev: Evaluate existing work in the same worktree and branch
        Dev-->>Harness: Delivery outcome
    else Retries exhausted
        Harness->>Access: Publish User Action Required with cause and question
    end
```

### UC-014: Restart interrupted work that cannot be resumed

Same as UC-013, but replace step 5 with the following:

5. The replacement agent evaluates the existing work and determines that it cannot be resumed. It preserves the interrupted workspace and candidate, records why continuation is unsafe, and starts a fresh attempt only after confirming the prior worker has stopped and the new assignment has exclusive ownership. It updates the work item as delivery proceeds.

### UC-015: Record an explicit human decision on a pending request

A live compatible runner coordinates access to the backlog. The human user supplies the observed item revision, question or blocker, and any named candidate.

1. The human user submits Allow, Cancel item, or an exact selected/free-text answer through the decision CLI, using the project configuration and the observed source record.
2. The harness serializes the request with other access calls for that item and backlog-wide access calls and passes it to the configured access agent with a stable decision identity.
3. The access agent validates the current authoritative main/worktree source, revision, pending question and candidate. It preserves the original decision across verified unrelated record updates, revalidates the latest revision for the write, and refuses changed questions, candidates, scope or conditions. Allow accepts a single affirmative path, including resuming a check after a requested manual prerequisite. For example, clicking Allow on an unlock prompt authorizes the browser-access recheck. The worker measures whether access is available. An ambiguous implementation choice or missing input requires an explicit answer.
4. The access agent records only that decision, preserves history/candidates, performs the tracker-defined state transition, and reads back the persisted outcome. For Git-backed filesystem records, it commits the owned item changes and verifies the committed decision before reporting success. Cancel explicitly cancels the item.
5. The harness returns the structured persisted result. Repeating the same request returns the recorded decision without applying it twice. An existing historical resolution is reported without applying it again, including any stale-status reconciliation requirement. If persistence cannot be confirmed, the outcome is unknown; submission is not success.

For a Blocked item, the human user can instead submit a comment and request a retry. The access agent verifies the same blocker and revision and checks for an active assignment. It records the exact comment and moves the item to Ready for reassessment on its preserved work. The developer can report Blocked again if the cause persists.

Before subsequent dispatch under UC-001, the access agent copies the published decision into the assigned worktree and verifies the exact answer/approval there, preserving existing delivery work. An incomplete or conflicting handoff prevents selection.

Delivery and integration do not run as part of this command. The tracker remains responsible for its conditional-update and transaction semantics.

### UC-016: Recheck blocked work

The scheduler owns each directly Blocked item until it confirms one of the transitions below. Recent progress and the item detail show the latest completed recovery attempt and its recorded time. Repeated checks of an unchanged failure share one incident. A tracker outage preserves the date and items from the last successful board read. [Failure handling and recovery deadlines](design/failure-checks.md#when-the-entire-backlog-cannot-be-read)

An open assignment follows the [dispatch and restart rules](#required-behavior-for-reliable-file-backlog-dispatch) first. Checking its writer consumes zero recovery attempts. Ask the user only for a specific decision or permission that requires them.

Recovery requires an item ID from the tracker. A missing ID fails before any agent call. The recovery agent reads the named item, its prerequisites and the outcome of earlier attempts. It returns exactly two fields. `next_status` selects Ready, Awaiting Review, User Action Required or Keep. Keep supplies the next technical check in `work_item_update.instructions` and leaves the tracker untouched. `work_item_update` is null when the current item contains enough information. A status correction alone is a complete response.

The harness routes a provider-confirmed unfinished prerequisite directly to Queued. Recovery and reconciliation assessors cannot select Queued. An adapter returning it fails assessment before publication and uses the existing retry allowance. The direct dependency handoff needs only `{"next_status":"Queued","work_item_update":null}`. If another agent needs new instructions, the update describes what that agent should do and how to recognize success. For example, `{"next_status":"Ready","work_item_update":{"instructions":"Run the saved pricing test. Check that a correct refusal passes."}}`. The recovery agent considers likelihood when choosing a next step. The response contains only information needed on the work item.

The optional update has one supported form for its purpose: instructions for a worker, a candidate and branch for a review handoff with optional instructions, or a question with context and choices for the user. The harness validates the recommendation against the revision the agent read, makes the status change and records only supplied additions. When instructions change, replace the current recovery plan. Earlier plans remain in version history. It verifies the committed result. An unchanged status with no addition produces no work-item write. If the runner previously declined that exact Ready revision, confirmation clears its scheduling exclusion. The next scan can dispatch it if it is still eligible. A confirmed handoff ends the wait for that occurrence. If a later attempt reports the same obstacle, it is eligible for recovery immediately, even when the normal blocker interval is long.

| What the agent finds | What the harness records | What happens next |
| --- | --- | --- |
| The only error is the recorded status | The correct state alone. | Ordinary scheduling resumes for that state. An identical result creates no update. |
| A developer has a concrete next step | Ready. Add instructions only if the existing item is insufficient. | Prepare the existing assignment when available. |
| A candidate already exists for review or integration | Awaiting Review, with the committed candidate and branch. | The integrator checks the existing review, obtains any missing independent review, and verifies integration gates before merging. |
| A valid prerequisite is unfinished | Queued with the existing dependency link. | Wait for the prerequisite. |
| Progress requires the user's answer | User Action Required with one visible question, its context and choices. | The user answers on the dashboard. |
| The old plan failed and there is no credible authorized repair | User Action Required with a concrete decision about how to proceed, enough context to choose, and the effect of each choice. | Resume after a recorded answer. Only the user may deprioritize an item. |

The file tracker exposes a separate recovery update command. The agent assesses the item read-only. The command verifies the project branch, item revision and eligibility and publishes the update. The existing tracker determines dispatch from that update, including after restart. A status proposal cannot approve a candidate, declare delivery complete or deprioritize work. A count-only tracker uses the same per-item exit rules. A positive count triggers read-only enumeration of the current item identifiers and revisions. The runner reserves a persistent assessment allowance for each item. With a configured recovery command the tracker validates and applies the recommendation directly. Otherwise the access adapter receives the exact recommendation and revision to publish, followed by an independent read of that item. A missing record, changed revision or unconfirmed write cannot count as a successful transition. The access adapter uses the project's existing status mapping. These steps never authorize product work.

**Recovery transitions and exceptions.** Blocked identifies a newly reported obstacle that the harness must route. A recovery assessment must select an exit. The recovery agent may propose workspace repair, prerequisite repair or investigation as work for the next developer. A repair may start as soon as the developer can take its first authorized step, even when the original delivery step cannot run. Preparation preserves local changes and the original candidate. Uncommitted moves to Holding do not authorize deferral.

**Held Ready assignment repair (2026-11-17).** At harness revision
`2409ecee3595e026a22bcb8596025afafda632f7`, `Agents.reconcile_file` saves
`hold=True` whenever the lifecycle snapshot supplies a detail. The file observer
suppresses an unchanged held Ready snapshot. For
`prove-read-only-inspect-ai-execution`, its assigned item had unpublished changes
at checkpoint `269981c1c826c4a8b59400d8ea5aba6f0fa06157`; no developer owned the
assignment and six dependent items waited. The preservation finding became a
permanent scheduling exclusion. `Agents.ready` also permitted workspace repair
but later required decision reconciliation to finish before returning the
assignment, preventing the developer from receiving that very repair.

An unchanged held snapshot may offer ordinary Ready dispatch only when the
provider verifies an eligible Ready item, clean primary record, and a bound
single-workspace assignment with unpublished changes and no conflicting decision,
diagnostic or prerequisite. The hold still prevents treating those bytes as
published integration evidence. The controller uses the existing preparation
path. When a confirmed preparation refusal exists, `Harness._registered_resume`
revalidates the exact Ready revision and Git binding, and
`Harness._dispatch_registered_resume` checks capacity and exclusive ownership
before recording activation and launching the preserved assignment. Otherwise
ordinary preparation may assign the explicitly authorized workspace or decision
reconciliation repair as the first developer step. The developer must verify the
exact published answer and reconcile the owned record before dependent product
work. Conflicting answers remain excluded.

This uses existing Ready events, refusal receipts, registered resumes, recovery
allowances and backoff. A second recovery assessment followed by deleting the
watch was rejected: an already authorized repair needs neither a new decision nor
a new scheduling state. Refused or invalid assignments follow existing bounded
recovery; occupied assignments wait for their owner, and provider failures defer
admission until reread. Restart revalidates persisted resume bindings and worker
ownership; it cannot duplicate a worker or replenish recovery allowances. New
decisions and revisions supersede the old offer. No retry timer, unconditional
hold removal, implicit approval or dirty-work publication is introduced.

**Activation evidence, 2026-11-18.** Incident
`technical-recovery-handoff-20261118T005230169887Z` identifies a source/installation
mismatch, not another missing recovery algorithm. Installed harness
`ff3cc9576e94` still proposes generic retry-or-pause questions for technical
recovery. The current file provider rejects those proposals with “Technical
recovery needs repair. Preserve the item and its decisions.” Saved receipts for
`retain-prepared-assignments`,
`process-human-submissions-without-waiting-for-agent-work`, and
`resolve-circular-claim-waits` show repeated rejected recovery, without a pending
write or registered resume. Canonical `b41730ebcbce` contains correction
`7590838`; staging that version is not activation or an accepted handoff.

The activation owner must preserve the existing state, role configuration,
assignments and decisions, then read back the running source identity and each
accepted recovery handoff. The observed controller's stdin is `/dev/null`, with
no TTY; its supported pause/resume input is unreachable. Ctrl-C cancels active
workers, so it is not a safe drain operation while those owners remain live.
Do not overwrite the installed source under running processes or clear receipts
to simulate success. Retain the staged release and report this activation
limitation until the controller can be stopped without interrupting its owners
or an explicitly authorized supported replacement path is available.

The associated Inspect follow-up had a separate record defect: access-failure
history was inserted between Status and the remaining metadata in checkpoint
`e40bae798`. The parser consequently could not see its Work Item ID. Assigned
checkpoint `551bc0d2e` moves that unchanged history below the complete header;
it preserves decisions, status and unrelated working files. The provider now
verifies the original assignment and offers changed-fingerprint reconciliation.
That access assessment is not yet an accepted development worker. Likewise,
notification preparation must preserve the original investigation history and
reconcile the recorded row-45 and recovery answers in its original assignment;
a live preparation owner excludes a parallel repair actor.

| Trigger or result | Owner and next operation |
| --- | --- |
| Worker publishes Blocked, a watchdog deadline expires, or a refused Ready version has no verified reusable assignment | The runner schedules recovery for that item and preserves the prior assignment. It checks the tracker again before using an agent response. |
| The repair, investigation or original task can start | Publish Ready and only missing instructions. Preparation hands the existing workspace to the developer when safe. Apply the file preparation refusal rule above. |
| A valid prerequisite is unfinished | Publish Queued. Its prerequisite owns the next action. Completion of every prerequisite wakes reconciliation and permits Ready if eligible. |
| A prerequisite is abandoned, superseded, or archived without completion | Recover the item that declares that dependency. Identify an authorized replacement or ask which dependency its owner wants to use. Never queue work behind a prerequisite that cannot complete. Further dependents stay Queued behind the item being repaired. |
| A candidate is ready for review | Publish Awaiting Review with a verified branch and commit. The integrator owns review and integration. |
| Only the user can resolve the obstacle or select a different direction | Publish User Action Required and its answerable question together. An answer resumes the applicable workflow. An explicit user decision is required for Holding or cancellation. |
| Another actor changes the item, it leaves scope, or reaches a terminal state | Recheck epic membership when reading the item and when conditionally publishing the change. Discard the stale proposal. Follow the current record. Recovery has no authority to reopen, complete, hold, or cancel the item. |
| A model times out, proposes an invalid state, returns unusable fields, or preparation repeatedly declines the proposed repair | After two assessment reservations, record the current obstacle and defer the next assessment until a scheduled recheck. On the same declined Ready assignment, retry preparation after backoff. A verified answer can proceed directly through the file handoff. When the obstacle persists, the assessor can return Keep with the next technical check. This records the check and schedules a later observation without writing the tracker. |
| The tracker cannot be read, the write is rejected, or publication is interrupted | Reread before retry. Keep a pending operation and retry after a delay. If the tracker stays unavailable, report the service failure once per incident and continue serving other items. When service returns, verify the current state and finish the handoff. If the item exhausted its four passes, rearm it after the service repair. A durable transition requires a writable tracker. |
| The runner pauses, restarts, or has no developer capacity | Pausing suppresses new work. Restart observes current state and resumes pending recovery. Recovery has a separate slot. Other due items get a turn even when one item fails. On shutdown the controller closes admission before cancelling outstanding calls. A provider response arriving during cancellation cannot start another poll. |

### Recovery progress guarantee

Both named schedulers call `DispatchReceipts.start` for every `unblock` event before running recovery. The first admission starts with four available passes. A single SQLite transaction reserves the event and consumes one pass for the item. A duplicate start cannot reserve an in-flight event. A timeout, crash, controller restart, changed refusal text, new item revision or partial write cannot return the pass. On the next otherwise eligible admission after all four are used, the scheduler parks recovery for that item. It preserves the answer, saved publication and diagnostic.

The remaining number of passes is a nonnegative integer that strictly decreases at each admitted recovery operation. Therefore one episode can admit at most four operations, including attempts to replay a partial write. Repeated polls of parked work make no recovery-agent call and set no immediate retry timer. Other items have separate counters. The provider can still be polled. A confirmed handoff to Waiting, Awaiting Review or User Action Required, or a confirmed non-Blocked delivery outcome, ends the episode. A recovery proposal that merely puts an item back in Ready leaves its counter in place.

**Progress assumptions.** A running, unpaused controller must receive scheduling time. Reads and writes must complete within their deadlines, an eligible developer needs available capacity, and the saved branch must still verify. With a confirmed answer and an available pass, the scheduler can release the exact refusal, prepare the assignment and dispatch it. A newer decision or a competing writer can rightfully prevent that dispatch. Parking bounds the work even when the external obstacle persists. After repair, the coordinator or operator runs `agentic-harness --config CONFIG --recheck-recovery ITEM`. It rearms only parked work for that item. The next ordinary poll rereads the tracker. Pending writes retain their operation ID and must pass ownership and revision checks. Repeating the command before a new park grants no additional allowance.

This guarantee covers named blocker recovery. It assumes the tracker and runtime deliver observations and the controller eventually runs. It does not promise delivery during a permanent external outage or bound unrelated agent work.

**Interrupted file publication.** Before changing the work item or its series link, the tracker records the primary branch, original revision and exact changes for that item in a pending transaction under Git’s private directory. The scheduler can discover it even if the interruption left both copies of an item on disk. It routes the transaction back to the tracker before offering that item to a worker. The tracker checks the branch, worktree, Git index and committed files. It finishes the saved change if those paths still match the original or intended contents. A commit that already contains the complete change only needs acknowledgement. An unexpected edit or branch change stops publication and preserves the new contents for reconciliation. Resumption never asks an agent to reconstruct a decision. A writable tracker and exclusive ownership of the affected files are necessary to complete the write.

**Interrupted tracker updates.** For a tracker without a recovery command, the harness saves the named item, its original revision and status, scheduling evidence, scope and exact proposal before starting the writer. The writer records the update ID together with its changes. If the tracker needs multiple writes, it stores the instructions, review handoff or question before exposing the new status. A poll also checks unfinished writes for the current scope, even if the Blocked count is zero. Until readback confirms the handoff, the runner excludes that item from preparation and integration. If the same item also has an outstanding check on a stopped worker, finish the pending publication first. Only the saved operation for the current epic may proceed. Then check the worker’s handoff against the updated tracker. A restart reads the saved proposal before asking another assessor. A count-only runner also retains the named operation when using a transactional file writer so an interrupted move can be found even while the tracker cannot count its backlog. The file command finishes its saved move and verifies the resulting handoff. If the tracker already contains the requested status and handoff, the runner acknowledges the change. If only part of this update is present, the runner completes it conditionally at the current revision. If a newer independent update has taken ownership, the runner follows the new disposition. A confirmed refusal with the original record unchanged returns to bounded assessment. After a write times out without an acknowledgement, the harness can replay the same update once on that exact unchanged revision. A second unchanged read returns the item to bounded assessment. If the status landed without the complete handoff, retry the original proposal at the current revision only after confirming that the latest change belongs to this operation. A newer independent decision always takes precedence. This allows another plan when only one kind of write is failing. An unavailable tracker leaves this operation pending for a later check. Each independent read checks the latest change to the item so an older update ID cannot authorize overwriting a later answer.

**Recovered Ready items in count-only scheduling.** Before reserving a named Ready handoff, reread the proposed instructions, the current revision and epic membership together. A later independent edit or move can supersede the repair even while the status still says Ready. Keep the item ID and confirmed Ready revision until the runner prepares that named item. Generic selection excludes it while this handoff is outstanding. A failed or interrupted preparation wakes recovery even when the tracker reports zero Blocked. Recovery rereads the item and checks the assigned workspace. A new Ready revision gets a fresh preparation, a different status ends the old handoff, and a refusal on the same revision counts toward the existing assessment limit. Other items keep their ordinary admission path.

The allowance ends when the runner confirms delivery for integration, a review handoff, a dependency wait or a user decision. When a worker with an open recovery attempt reports Queued or User Action Required, count-only scheduling checks the published status before ending that attempt. Use the tracker status command when available. An agent-managed tracker uses one read-only observation of the item. Failed or contradictory reads preserve the allowance. A confirmed escalation to a user decision also ends the attempt. Starting a worker that reports Blocked again preserves the allowance. A new episode or an explicit recheck after repair restores the four-pass allowance. After the first two assessment reservations, the runner defers for a new diagnostic before assessing the same observation again. The runner rereads the blocker, prerequisites and current disposition each time.

File observer mode selects one current item per assessment, protects that item from competing assignments, and gives preference to items assessed least recently. Default mode checks the named inventory at the blocker interval and after a worker reports blockage. A failed recovery schedules that item for the shorter retry interval. The next check wakes at the earliest retry due for an observed item, including after a restart. Items that have already moved on do not cause extra discovery calls. GitHub returns named issues in one paginated read. An agent-only tracker returns named records in one read-only inventory. A file tracker with a count-only command enumerates names through the access adapter only after a positive count. If the count or the list of names fails, finish known pending updates by item ID and retry discovery at the shorter polling interval. Log the discovery failure once until the tracker recovers. Each in-scope item has its own due time. A newly reported blocker can wake that wait. A pause suppresses new assessments, and restart reads the current backlog before resuming. Built-in counts and file observations use no model. An agent-only tracker incurs one read-only inventory call per check.

Development agents may also report `waiting` or `blocked` after publishing and
reading back the corresponding lifecycle checkpoint without unfinished product
changes. These outcomes free capacity without consuming retries or moving the item
to Holding. Dependency reconciliation and recovery follow the configured scheduling mode.

## Thread housekeeping

By default the harness checks at startup, then waits 60 seconds between passes, including while delivery is paused. It considers unpinned Codex chats in the project and its managed worktrees. The chat must be idle or unloaded, and its last turn must have completed, failed or been interrupted. Both the turn end and the last update must be more than five minutes old. Cleanup rereads eligibility immediately before archiving.

Pin protection depends on the desktop reporting the Pinned section in chat metadata. When section metadata is absent, cleanup uses the activity checks alone. The human user can configure the interval and minimum age, disable cleanup or request a single pass. Backlog and merge agents are also instructed to archive their own finished chat when their runtime supports it. The periodic pass uses no model.

Cleanup also notifies the local desktop of persisted archives so its sidebar can
drop stale entries. Each pass replays the project's existing archives, allowing
notification recovery after the app was closed. Archive persistence and desktop
notification failures are reported separately; a notification is not proof of a
rendered UI result. No model or agent performs this notification step.

## Not supported use cases

- Manually selecting a specific work item for execution.
- Automatically choosing the human user's answer, approving alternatives implicitly, or executing delivery/merge as part of a decision submission. UC-015 records an explicit decision through the tracker; subsequent ready-item dispatch uses UC-001.
- Direct backlog mutations or product cherry-picks by the scheduler. Access agents own lifecycle transactions and the integrator owns product merges.
