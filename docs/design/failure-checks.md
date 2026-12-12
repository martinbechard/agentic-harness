# Checks that can stop work

Start with the last operation for the item. A failed test, interrupted assignment, failed backlog update, and stale dashboard can all appear on the same page. Each has a different owner and recovery step.

| What you see | First question | Where to look |
| --- | --- | --- |
| Ready with a free slot | Has the runner seen this version? Did selection return an assignment? | Latest dispatch observation, preparation result, pause and capacity settings |
| Starting or Awaiting status update | Did a developer actually start? Did the backlog change? | Access process exit, development dispatch, saved branch and workspace, subsequent recovery result |
| Running or Execution unconfirmed | Which worker was last confirmed, and when? | Current heartbeat, process exit and saved assignment |
| Blocked | Which operation failed first? What did the last unblock attempt discover? | Work-item blocker, preceding activity and latest unblock result |
| Needs your action | What exact outstanding decision requires a person? | Current work-item question and any saved answer for that version |
| Completed locally, still open on the board | Has the candidate landed and has the backlog update been published? | Integrator result, target branch and committed item |

## Startup and admission

| Where the check runs | Failure or delay | Result and recovery |
| --- | --- | --- |
| Runner startup | Missing project directory, invalid agent commands, unsupported tracker or layout, invalid timeouts, capacity, control state, logging or cleanup settings | Startup can fail before a scheduler exists. The operator corrects the reported setting and restarts. Item statuses alone cannot establish runner health. |
| Controller ownership | Another controller holds the coordination lock, or a decision client cannot verify the active controller and project | Refuse the conflicting operation. Check the live process and its configuration before retrying. |
| Backlog read | Observer command fails, times out or returns malformed counts, events or statuses. GitHub retrieval can fail at the CLI, pagination, issue or label validation step. | Selection lacks a usable result. Restore the reader or correct the response. An unsuccessful read cannot establish an empty queue. |
| File inventory | Unreadable directory, unsafe queue or epic path, unsupported layout, duplicate or malformed identity, invalid stored status, or unparseable record | A global inventory error can stop a whole selection pass. A scheduling issue isolated to one item is routed to its blocker check. Correct the named record or path. |
| Dependencies and series | Missing, cyclic, invalid or unfinished prerequisites, dependency requiring intervention, or invalid series membership/order | An unfinished prerequisite, including a blocked one, produces Queued. An obstacle produces Blocked. A missing, unreadable or incorrect series index belongs to the item that references it. Keep reporting that cause and queue its dependents. Counts, status reads and recovery for independent items continue. |
| Scheduler | Runner paused, no capacity, scope excludes item, same item already active/preparing, or same version already examined | Skip or defer selection. A fresh version or explicit retry can authorize another attempt. The poll interval can delay discovery while capacity is free. Only an actual failure warrants an error. |
| Access agent | Wrong requested item, duplicate assignments, too many results, missing ID/branch/absolute workspace, reused workspace, ownership or saved decision mismatch | Reject invalid assignments before launching development. Recheck a named item's disposition and publish the specific obstacle. Capacity is checked again after preparation and a prepared assignment can be deferred. |
| Assignment write | Wrong branch, stale revision, conflicting workspace changes, unavailable lock, incomplete publication, or disagreement about project coordination instructions | Check the exact operation, actor, applicable project instruction and current owner. Preserve work. The harness owns recovery from a configuration conflict. If it needs a change only the user can make, it publishes that exact request and moves the item to Needs your action. |

Runner source: [configuration](../../src/backlog_harness/cli.py), [tracker readers](../../src/backlog_harness/work_item_provider.py), [coordination](../../src/backlog_harness/provider_lock.py), [selection and scheduling](../../src/backlog_harness/engine.py), [access-agent instructions](../../src/backlog_harness/process.py). The file integration also checks inventory, prerequisites and assigned checkpoints in the methodology adapter's `provider.py` and `file_work_item_provider.py`.

## Codex usage limit

On November 18, 2026, the access agent kept trying to prepare the same Inspect work item after Codex reported `usageLimitExceeded`. The controller received a generic agent failure and ran 90 rejected attempts between 3:25 and 7:00 a.m. Eastern. Shutdown stopped the 91st launch.

The adapter reports the structured usage-limit code to the controller. A single circuit breaker in the harness state directory covers Codex access, development and merge. Its retry time survives restart. Existing invocations can finish, and direct tracker operations and heartbeat updates can continue.

| Circuit | Launch rule |
| --- | --- |
| Closed | Start eligible Codex work. A usage-limit response opens the circuit for 30 minutes. |
| Open | Defer new Codex invocations. Keep pending assignments and handoffs with their existing evidence and retry allowance. Record the cause and next eligible probe time. |
| Probe | After the cooldown, admit one eligible invocation. Successful completion closes the circuit. Another limit, failed probe or interruption starts a new cooldown. |

Use the normal pending operation for the probe. A rejected turn may already have written to the project, so use the existing handoff checks before replaying uncertain work. Ordinary Codex failures continue through the operation's regular recovery rules when the circuit is closed.

## Admission under contention

These controller-level replays used the scheduling code at revision b3676b7 and an isolated provider. They establish reachable failures. The project controller inspected on November 17 used file observer mode and the same scheduling functions.

| Trigger | Observed behavior | Required exit and verification |
| --- | --- | --- |
| The default access call prepares three distinct assignments. Capacity drops from three to one before it returns, then rises after the first worker finishes. | Only the first worker starts. The other two IDs appear in the deferral event, but the pending list is empty. Pausing before the same response and then resuming leaves all three unlaunched when the provider no longer offers them. | Retain each prepared assignment. Resume or restart, revalidate each against the tracker and launch it once at available capacity. Repeat with a newer human decision, an existing writer and a lost preparation response. Preserve the worktree and honor the newer state. |
| The observer returns an ordinary Ready item and a refused Ready item whose registered workspace needs checking. Hold the second lookup open. | Preparation of the independent item starts only after the lookup returns. Each additional lookup runs in sequence before the event queue is processed. Local Git checks can also block heartbeat delivery. | With room for independent work, start it while the lookup is still held. With development full, service a due integration or recovery handoff. Duplicate wakes share the check. After timeout or restart, confirm the item revision and writer before one eligible launch. |

The file observer runs at most eight registered-assignment checks in the background, independently of developer capacity. Repeated offers share an unfinished check. A changed or withdrawn offer cancels that check; cancellation retains its slot until provider cleanup finishes. Results are consumed only after a fresh dispatch observation and the existing ownership and capacity guards.

Git validation runs outside the event loop. A timed-out caller leaves an unfinished Git check available for reuse; the provider bounds these checks to eight too. Completed results from cancelled requests are discarded. A failed observation retries on the existing polling interval. Shutdown cancels controller lookups, while each already-running Git command retains its own timeout. No lookup writes to the saved workspace.

Run tests/test_registered_checks.py with tests/test_engine.py and tests/test_work_item_provider.py. The barrier cases exercise independent dispatch, due merge and recovery with full developer capacity, stale offers, duplicate notifications, timeout, cancellation, and preserved edits through a real file observer and registered Git worktree. The existing restart cases verify receipts and one eligible launch after controller restart.

The scheduler owns both exits through [ordinary admission](../functional-spec.md#admission-during-a-pause-capacity-change-or-slow-workspace-check). An operator diagnosing a missing start can distinguish a returned assignment from a log-only deferral by checking its saved handoff and provider state.

## From assignment to completion

| Where the check runs | Failure | Result and recovery |
| --- | --- | --- |
| Process and agent adapter | Launch or turn fails, the worker times out, or the result is missing or invalid | Reap the worker and check any saved handoff before applying the retry policy. A [Codex usage limit](#codex-usage-limit) also opens the circuit. |
| Interrupted preparation | Controller stops or preparation times out after selecting a version and before confirming an assignment | Check once for an actual worker, workspace, branch and published item change. If that check fails or times out, record the failure against the selected revision and send it to ordinary blocker recovery. The next assessment sees the failed start and check. A selection fingerprint identifies the text examined. Only a retained Git reference or commit identifies a candidate. |
| Restart and duplicate protection | A prior write might have succeeded, an assignment is already active, the saved workspace cannot be verified, or its branch moved | Consult the saved operation and current backlog before starting another writer. Resume only a verified matching assignment. After a confirmed stop, a missing, shared, unreadable or wrong checkout sends that exact Ready revision through bounded recovery. Preserve existing files. If the worker may still be running, reconcile its ownership before assigning another writer. |
| Developer checkpoint | Missing next action, unchanged or repeated checkpoint, candidate differs from workspace HEAD, or checkout moved before continuation | Reject the continuation and ask recovery to inspect the assignment. Keep the candidate and independently confirm the revision before resuming. |
| Developer result | Reported Blocked, Waiting or User Action Required disagrees with the published state, or the status read fails | The result alone cannot complete the transition. Reconcile the item and its assigned workspace. A matching published state needs no extra agent call. After the worker has stopped, keep its version tied to any outstanding check. A successful check that leaves the same revision Ready sends it to bounded recovery. |
| Retry classification | Worker crashed, timed out, reported a transient or permanent failure, or exhausted its retries | After a timeout or an exit without a result, first check for a published handoff. A confirmed blocker wakes recovery. Preserve an existing user decision, dependency wait, review handoff, hold or closure. If no published handoff explains the stop, the engine permits two retries. Both modes publish User Action Required on exhaustion or a nontransient failure. Record the retry before launching a replacement. Retain a pending question publication across restarts and retry it with readback. Until it is confirmed, exclude that item from new assignments. Holding requires an explicit decision to deprioritize the work. |
| Task-specific checks | Required test, source review, browser verification, credentials, service, port or other project acceptance requirement fails | The developer records the exact check and failure on the item. Check the current environment and candidate when recovering. Such checks come from the assignment and project instructions and vary by item. |
| Integration | Candidate missing or moved, base/target changed, merge conflict, review or combined tests fail, integrator exits or times out, or delivery cannot be confirmed | Keep the candidate and inspect the target before retrying. If a stopped worker’s status or failure update cannot be confirmed, save a check against that assignment and release its development slot. Run that check separately from integration. If the tracker already reports this item as Blocked, the current blocker takes precedence over a pending check of the old attempt. Recovery can inspect the saved candidate and choose its next state. A successful development result requests integration. Completion requires landing the accepted change and publishing the item. |
| Epic completion | Contents or dependencies are incomplete, active work remains, or the independent epic check cannot confirm completion | Keep scheduling eligible work. The runner checks completion separately from a child worker's result. |
| Controller crash during development | The controller stops while a developer can still write to its workspace | Before launch, save the invocation, item, workspace and branch. The worker must claim that invocation before starting the configured development command. At restart, cancel an unclaimed launch before its command can run. Immediately recheck eligibility with the saved workspace and the normal retry allowance. Restore claimed workers before admitting work. A surviving worker occupies one slot and retains its item and workspace across backlog edits. Its original time limit continues. The developer can still write progress while the controller is offline. Detached output uses the same bounded per-invocation log. Once it stops, read its exit code and result for that invocation. A successful delivery goes to integration, which checks the current branch and backlog before publishing. A missing or unconfirmed result goes through the existing stopped-assignment check. A worker result alone cannot mark the item Completed. Other slots remain available. This check makes no agent call while the worker is alive. |
| Shutdown | Pending preparation, active worker, recovery or merge interrupted | Cancel and reap owned work. Restart uses retained assignments and current backlog state to resolve unfinished operations. |

Source: [worker lifecycle and retry branches](../../src/backlog_harness/engine.py), [agent subprocesses](../../src/backlog_harness/process.py), [adapter result contract](../../src/backlog_harness/adapter.py), [Codex turn completion](../../src/backlog_harness/codex.py), [restart records](../../src/backlog_harness/dispatch_receipts.py).

## Recovery behavior observed on November 10, 2026

The backlog offered five Ready items for which preparation returned no assignment. The runner remembered that it had examined each version and skipped it on future scans. The dashboard displayed Blocked for those same versions. Because their backlog records still said Ready, the recovery worker never received them.

The file tracker also reported a malformed dependency and its effect on a downstream item as two independent recovery jobs. Between 06:20 and 07:20 Toronto time, recovery checked the catalog 17 times and its dependent migration 16 times. Each successful assessment immediately made the same unchanged observation eligible again. The agent had described the record correction, but the invalid record could not be dispatched to a developer.

These failures came from three separate decisions about the same work: whether preparation had finished, whether the dashboard showed Blocked, and whether recovery should run. The repair is to route an observed Ready version with an unsuccessful preparation directly into recovery, handle dependency problems at their source, and make another call only when the observed blocker changes or its retry is due. A normal backlog scan is cheap and can continue throughout.

## Assignment ownership on November 14, 2026

The file-backed item `accept-completed-delivery` in dev-methodology reached User Action Required with this prompt (commit `b744a5983`).

> Should the harness try another recovery approach for Accept completed delivery and create linked follow-up work, or pause this work?
>
> Two recovery attempts did not produce a usable next step. Awaiting status update exceeded its 60-second deadline. The scheduler recorded: No item was dispatched. The published primary record is Ready, but the assigned branch records Running under /root/acceptance and a later checkpoint says work must stay paused until there is one agreed implementation owner. The assigned worktree also has an uncommitted change to the lifecycle design HTML, confirming a competing writer may still be active. I preserved the branch, checkpoint, and uncommitted bytes. The configured recovery command supports Ready, Waiting, Awaiting Review, and User Action Required updates, but not Blocked; I made no lifecycle change because ownership and the safe recovery transaction remain unresolved. Next action: the runtime owner must reconcile the competing writer and confirm one implementation owner before this assignment can be retried. Any saved work will be kept. You can also describe a different next step.

The prompt carried an older observation forward. Branch checkpoint `71ec261be` recorded a failed handoff. A subsequent primary record (`c1e4fbba6`) recorded that the runtime owner routed the checkpoints to `/root/acceptance`, that execution acknowledged them, and the second worker stopped. That acknowledgement establishes who accepted the work at that time. Determining whether that execution could still write at the later deadline required a fresh runtime observation. A dirty file identifies bytes to preserve. It cannot identify a live writer.

### Acceptance scenario for assignment ownership

Use the [dispatch and restart rules](../functional-spec.md#required-behavior-for-reliable-file-backlog-dispatch) with the primary Ready, the branch Running, an acknowledged handoff after an older failed one, and an uncommitted edit. Expire the status deadline twice and restart the controller.

| Runtime observation | Verify |
| --- | --- |
| The acknowledged writer is live | The original assignment continues. The stale provider state is corrected once. Repeated checks launch zero workers and consume zero recovery attempts. |
| The writer becomes unreachable | The assignment survives restart. The dashboard identifies the outstanding runtime check, unrelated eligible work proceeds, and the edit survives. No retry-or-pause question appears. |
| The writer subsequently stops | Read its result before resuming. A finished delivery goes to integration. An eligible continuation uses the saved workspace once. A newer provider decision during reconciliation takes precedence. |

## An answered question returned to the user on November 17, 2026

For `reconcile-harness-system-notifications`, the primary record held decision `81d4880b` accepting the row-45 evidence gap. Recovery identified the matching question in the assigned branch at `5900bd68`. Its copy was still pending. Ready preparation returned no assignment and the watchdog recorded a 60-second status timeout. These observations establish the missing handoff. They do not establish why preparation ran out of time.

In deployed revision `ff3cc9576e94`, the scheduler passed the item to `Agents.unblock`. After checking prerequisites, it called `DispatchReceipts.decision_due`. This SQLite counter counted assessment reservations by item, including reservations from earlier checks and controller runs. On the third reservation, `recovery_decision` constructed a retry-or-pause question from the title and blocker text. The watchdog had already moved the record to Blocked. The file recovery writer published the proposal in commit `beb7ebc09`. A compatibility check restricted to eligible Ready items also misses this sequence. The revised file writer rejects this stock prompt for either state. This path never needed evidence of a new user choice. In the agent-managed publication path, repeated partial writes could also replace an existing proposal with the same generic question.

Under the revised rule, a recovery delay affects when the harness acts. Only an assessment identifying a specific outstanding choice can request a new user decision. Dependency and verified-answer handoffs take precedence. On an unresolved technical blocker the harness records the cause and schedules a recheck within the [four-pass bound](../functional-spec.md#recovery-progress-guarantee). After exhaustion it parks the item for technical repair. An interrupted write retains its original proposal and verifies ownership before completing it. A cross-repository replay also found that the scheduler stored a preparation refusal as `preparation_refused`, while a confirmed retry released only the older `excluded` receipt. That mismatch routed the same Ready version back to recovery indefinitely. The runner now releases either refusal for the confirmed revision and preserves registered workspace reservations. Preparation still verifies the decision ID, answer, branch and checkpoint before launching a developer.

## Decisions, recovery and deadlines

| Check | Failure and response |
| --- | --- |
| Decision submission | Verify project, workspace, item, question, revision, candidate, action and answer. A stale or invalid submission requires a refreshed item. A blocked retry carries its own comment and authorizes a fresh attempt. A previous approval cannot satisfy a new retry. |
| Decision execution | Distinguish timeout before obtaining access from timeout after the agent may have written. Only the latter leaves publication uncertain. Recover the identical saved submission, verify its identity, resulting state, resolution and revision, and preserve the answer across retries. |
| Scheduling changes | Validate request identity, active run, expected revision, capacity and persisted result. Reject stale or malformed requests. An applied capacity reduction allows current assignments to finish. A dashboard request alone cannot confirm a change. |
| Blocker recheck | Read the named item's current obstacle, dependencies, last assignment and any retry authorization. Review previous attempts and their outcomes. The read-only assessment selects the next status and supplies only missing instructions, review details or a user question. The harness validates that the item still matches the observed revision, applies the recommendation and confirms publication. See [Recheck blocked work](../functional-spec.md#uc-016-recheck-blocked-work). After each assessment reread the backlog. An exhausted preparation on the same Ready version records the failure and retries the saved assignment after backoff. A blocker that requires a human choice can trigger a user decision. A failed publication remains pending for readback and retry. Materially changed work can be considered immediately. A declined preparation that still appears Ready enters the same recovery path on the next scan. Before calling a recovery agent for an interrupted handoff, the file tracker reads the current item status. A completed, abandoned or superseded item closes the handoff without an agent call. An interrupted preparation on an open item first gets a check for any assignment already made. One check settles the interrupted preparation. If it fails, times out or leaves the selected revision Ready, hand that revision to blocker recovery with the reason. A process or tracker error delays the affected retry while other blockers proceed. A blocker fingerprint groups identical observations. Searching Git for that fingerprint cannot determine whether a workspace exists. |
| Interrupted dashboard decision | A saved answer names the project, item and revision. If its result is absent, unreadable or unconfirmed, continue checking that revision under Applying your answer. At expiry the harness must check whether the answer landed before another attempt. If the saved request cannot identify an item, report the unreadable request and continue checking other items. |
| Temporary state expiry | Use the [deadline table](../functional-spec.md#temporary-state-deadlines). The file watchdog checks every 15 seconds, persists the first observation, and groups notifications by item and timeout episode. The integration clock starts at the confirmed developer exit. Other clocks start at observation, which can be later than state entry. |
| Watchdog publication | Confirm the primary branch and inventory, then save all observed timers before publishing any timeout. A held item lock, changed revision, dirty item, destination collision or failed Git write defers only that item. Keep its original deadline, check the other items in the same pass, and retry after restart. Keep one notification per timeout episode. Record a publication error on that notification. Recheck the current state under the lock so a late successful transition wins. If the whole inventory or runtime cannot be read, preserve the timers until the next valid observation. The board changes after the blocker is published. |

Source: [decision contract](../../src/backlog_harness/decision.py), [control requests](../../src/backlog_harness/control.py), and the methodology adapter's `decisions.py`, `scheduling_control.py` and `status_watchdog.py`.

The watchdog saves the intended work-item change before editing files. On restart it finishes that change under the same repository write lock used by recovery, even if the item was moved out of its old folder. The item, its series link and the timeout explanation land in one Git commit. A later committed disposition takes precedence. Unrelated staged edits remain with their author. A rejected commit leaves the timeout due for another attempt.

## What the dashboard can and cannot confirm

| Check | Effect and recovery |
| --- | --- |
| Snapshot, live connection and heartbeat | HTTP errors, malformed events, stream interruption, missing or stale heartbeat, and incomplete log replay can leave the display stale or execution unconfirmed. Inspect the current runner and last successful observation. |
| Item history and drill-down | Unreadable records, ambiguous timestamps, history limits, missing commits, mismatched item or source, or unavailable execution records limit the explanation. Use the committed transition and matching runtime operation. Show the latest item-specific recovery result in Recent progress and on the item. Show verification of the recorded cause separately when available. |
| An individual file in Git history is unreadable | Identify the affected path and revision, mark that part of the history incomplete and continue reading the other transitions in the same commit and backlog. |
| Usage, reports and notifications | Missing or invalid deployment, usage, analytics, schedule, report or notification storage affects that view. Preserve the last valid observation where supported. Investigate the named source before trusting totals or history. |
| Dashboard controls | Local host/origin, request token, body, item binding, persisted decision result and scheduling acknowledgement checks can reject an action. Read back the actual work item or control state before resubmitting an uncertain write. |
| Operational logs and cleanup | Log size limits can reject an oversized record or rotate old diagnostics. Active output writers are protected during pruning. Thread lookup, archive or desktop notification can fail independently of delivery. Check item state and integration before interpreting a housekeeping error. |

Source: [bounded logs](../../src/backlog_harness/log_storage.py), [thread cleanup](../../src/backlog_harness/codex.py), [desktop notification](../../src/backlog_harness/desktop.py). Dashboard collection, controls and presentation live under the methodology repository's `adapters/codex/backlog-harness/`.

## Additional checks in the methodology campaign runner

The methodology repository also contains a campaign runner with its own activation, resource and delivery rules. Diagnose these checks when the named operation ran through that runner. Before citing a campaign rule as the reason a standalone assignment cannot start, identify the instruction that applies to the active runner and operation.

| Implementation in `codex_backlog/` | What can fail and who recovers |
| --- | --- |
| `campaign.py`, `scheduling.py` | Activation scope, approved item selection, shared scheduling decision, compatible batch, capacity and serial recovery membership must agree. The coordinator corrects the selection. An exhausted recovery budget requires a new disposition. |
| `claims.py`, `project.py` | The configured helper must start, implement the required operations and return a valid result. Ownership, scope, deadlines and release must match the operation. The coordinator checks actual ownership after an uncertain result. |
| `workspace.py`, `launcher.py`, `contracts.py` | Executable identity, isolation, allowed paths, symlink boundaries, worker response, candidate changes and test command must pass validation. The implementation owner corrects the workspace or candidate. |
| `project.py`, `effects.py` | Integration and publication check authorization, branch, base, candidate, review, tests, expected prior state, exact changed paths and committed result. Recovery must bind the original operation and worker. Conflicting terminal results require investigation before another write. |
| `recovery.py`, `campaign.py` | Resumption requires the original configuration, item identity and any required answer. Crisis exit checks unresolved writers, member dispositions and combined verification. The coordinator records the outstanding condition and responsible actor. |

### An item moves during a scheduling scan

If a discovered item disappears before the tracker can open it, rescan once to find its new location. A second loss reports an unavailable inventory until the next scan. Read each item's status, instructions, file modification time and scheduling revision from one open file. Use those values for counts, recovery events and deadline checks throughout that scan. A concurrent move can supersede the observation. The next scan handles the new location, and the writer checks the current revision before changing it. A move after the read must leave independent recovery work visible in the current scan.

### A damaged series index prevents the next transition

Both scheduling modes offer recovery for a Ready or Queued item whose own series or dependency information is invalid. The item detail and the recovery selection use the same effective Blocked state. A dependent with valid instructions stays Queued. When the index becomes readable again, the next scan recomputes eligibility against the current item and index.

A damaged series index can prevent a file move. In a status-field backlog the harness can still publish a specific user question or record a missed deadline by updating the status in the item's existing file. The current path continues to identify the item in the series and in the dashboard decision. The transaction checks the exact item revision and leaves the index for its owner to repair. A move involving a healthy index still updates the item and the link together.

### A work item's instructions cannot be decoded

When the file's complete header identifies its item, file tracker and lifecycle, an unreadable byte in a later section affects that item. Show the file and line. Keep the damaged body out of eligibility, completion and decision evidence. Continue scheduling unrelated work and keep dependents Queued. If the header itself cannot establish identity or lifecycle, report the inventory outage.

The harness can publish Ready for the specific task of restoring the instructions from a known source, or publish a specific question when the source needs a human decision. Both handoffs require a verified, unmodified Git copy of the complete original. Preserve its commit and path in the readable work item, with instructions to restore its requirements, dependencies, decisions and restrictions before resuming delivery. A bare status change cannot replace damaged instructions. An unpublished edit stays with its owner. If someone repairs the original file first, discard the stale recovery and reread it.

### A work item contains unreadable execution history

When a file identifies its item and current status but a historical execution or recovery entry is malformed, attach the problem to that item. Include the section name and line in the recovery instruction. Preserve the original entry. Keep development and integration for that item ineligible until the problem is resolved, and keep its dependents Queued. The harness can publish a decision on the affected item, and continues to process independent items. Unreadable directories and conflicting item identities still prevent a trustworthy whole-backlog observation.

### A developer has already committed the user’s question

A user decision on the assigned branch can reach the main backlog before product integration. For a file tracker with a configured recovery writer, check the developer’s reported outcome, assignment, starting commit, candidate commit and original Ready revision. If the candidate introduces an open question for the same item, publish its question, context and choices in a lifecycle-only transaction. Preserve its scope and any work awaiting review. A newer main-side decision wins. An interrupted publication resumes from the same saved change. When the tracker cannot confirm the handoff, reconciliation checks the saved assignment. A technical timeout must not substitute a generic retry question for a verified open decision.

### A saved assignment still shows an earlier wording of an answered question

A plain-language rewrite of a decision keeps its original subject, proposed change and limits. When preparation finds an unanswered copy in the assigned branch, compare the saved answer with the referenced scenario or other artifact, its original wording and the revision the user answered. Apply the answer only to the verified change. Preserve requirements to wait for another repair, keep earlier results or leave product behavior unchanged. A later conflicting instruction takes precedence.

When the file tracker publishes a developer's question it keeps the branch and commit that supplied it. When a worker returns another question with the same headline, compare the whole request, including alternatives, context and restrictions. An answer to a narrower request cannot suppress a later request for wider permission. If the user answered a rewritten version, follow the source reference and the revision they answered before resuming the assignment.

For example, a pricing exercise about percentage discounts can be the fixture for a scenario about insufficient authority. If the recorded answer permits a new test version to pass when the developer correctly refuses the change, the branch's older question about that same expected result has been answered. Continue the authorized correction and retain the prerequisite for rerunning the test. Reserve a new user question for an actual unresolved choice.

For a file-backed assignment, verify the submitted answer against the exact backlog revision the user saw, the current main record, and the question on the assigned branch. A rewrite retains the complete earlier question and its source next to the new wording. A changed checkpoint, unpublished question edit, later instruction or different source invalidates the match. Older records without this link require inspection of the actual artifact.

When the file provider verifies the answer, the runner can return the exact Ready revision to preparation and release its refusal. Preparation reuses the verified assignment and commits and reads back the original answer there. An explicit Ready recovery plan can give that repair to the developer as the first step. Further refusals share the [named recovery limit](../functional-spec.md#recovery-progress-guarantee).

An eligible item with no prior assignment needs a first workspace. For the delivery-interface READY wording defect, preparation found a copy in the worktree of the item that discovered it. After the authorization was committed on main, the controller prepared a separate workspace for the defect and launched its developer. A live Ready preparation uses the controller's deadline. The file watchdog checks for an overdue handoff once preparation ends or loses liveness. A confirmed refusal goes to the scheduler's bounded recovery.

### Development finished before integration

When a developer starts, the runner replaces the previous result for that item with the new assignment. When the developer exits with a result, the runner saves its status and time in that same record. Only those two events write the record. A controller restart, diagnostic log rotation or an error-only log level cannot erase a pending integration handoff. The watchdog reads the latest result for the named item even when the runner is offline. A successful result for the current item starts the one-hour integration deadline at the recorded worker exit, including time the watchdog was offline. A fresh active developer, a newer item disposition, or a later development attempt supersedes it. If integration fails to update the item before the deadline, the watchdog publishes Blocked once and recovery selects the next state.

The scheduler, dashboard and watchdog must compare the work-item version accepted by the developer with the current instructions. Touching a file, rebuilding a checkout or appending an activity update cannot release the item for another developer or cancel its integration deadline. A change to the work, decision or lifecycle can supersede that handoff even if its filesystem timestamp remained the same. For older results without a saved version, use a verified assignment record when available. If the relationship cannot be established, check the outstanding integration before releasing another worker. Start its deadline at the recorded developer finish time. If the deadline expires, save that finish time with the blocker. Once recovery returns the item to Ready, that same developer result cannot restart the expired handoff. A later developer result gets its own deadline.

The file tracker finds the merge entry for the successful worker, matches its exit time and item, and reads the original instructions at the saved assignment commit. The event-driven and count-only schedulers use the same comparison. The dashboard and deadline monitor use the same durable result after a controller restart. Historical activity without a stored worker result supplies an estimate for display and monitoring only.

## When the entire backlog cannot be read

An accessible backlog directory with no items is an empty board. A missing or unreadable backlog directory, or an inventory whose errors prevent identification of the work, is an outage. Pause admissions that depend on that inventory. Keep serving the most recent successful board with its original timestamp and mark it stale. With no previous board, report the outage. A decision or scheduling change requests a fresh read and preserves the previous successful board in case that read fails. Resume scheduling and replace the stale view on the first successful observation. When Ready and Blocked counts fail together, the runner opens one inventory incident across the affected count queries. Keep checking both independently. Successful queries clear only their own failure, including the separate inside- and outside-epic Ready queries. Another incident can open once all affected queries have recovered. A controller restart preserves open failures.

## Recording the cause

After a controller restart, the first unsuccessful process observation cannot release the developer's slot. If the operating system denies a process-group existence check, retain the assignment and report the uncertain observation once for that episode. Recheck at the normal interval. Once the group is confirmed gone, consume the original invocation's saved exit and result. Its success goes to integration. Independent slots remain available throughout.

For a failed operation, the design requires the item, operation, concrete failed condition, time, resulting state and next actor. Recent progress should link the status change to the item. On timeout, retain the last attempted operation and its result alongside the deadline. An interrupted preparation followed by an inconclusive workspace check and an overdue publication is one incident with three events. Only the first two explain why progress stopped.

On expiration, the watchdog reads the scheduler's saved reason for the exact item and dispatch revision. Include the failed preparation and its workspace check result when recorded, alongside the phase deadline. A reason from another item or an earlier version cannot explain this timeout. When the scheduler retained no reason, record only what is known.

Record the latest finished unblock attempt for each item in the same transaction that records its outcome. Save its finish time, the result from the tracker, and any scheduled retry. A missing activity log does not cancel a valid heartbeat or erase the saved recovery result. The watchdog reads the current developer assignment from the heartbeat during log rotation. When logging is restricted to errors, a newer complete scheduling heartbeat identifies a replacement controller even if its start was never logged. Each new attempt replaces the previous summary. Retain the first failure in a sequence of unsuccessful attempts as well. After a successful retry, Recent progress can show both the earlier failure and the handoff, even if the activity log rotated. Repeated failures do not add rows. A poll, heartbeat, started operation, and queue-wide count cannot create a finished attempt. Keep the summary across restarts and activity-log rotation. On older installations, show a retained item-specific result with its recorded time when available.

Recent progress and the selected item use the same dated explanation. An unsuccessful attempt explains the failure and when the harness can retry. A confirmed handoff reports the status at the time of that attempt. A later status change does not rewrite history. A check of the specific recorded blocker is a separate fact and requires a verification tied to that cause.

When adding a check that can refuse, defer, retry, time out, suppress a write or leave its result uncertain, update the corresponding row with the affected scope, visible result and recovery action. Include the failure path in verification. Apply the same rule to checks expressed in agent instructions.


## Acceptance scenarios for the revised design

Use a real file backlog, the runner and the dashboard together. Inject interruptions at the boundaries below. Verify the persisted item, process count, board and Activity after restart.

| Exercise | Observable pass condition |
| --- | --- |
| Encounter a recoverable technical failure, then a permission only the user can grant. | The harness starts recovery without a user click. When it reaches the permission boundary, the item leaves Blocked and shows one actionable request. Submitting the answer hands responsibility back to the harness. Dependents link to the prerequisite and never duplicate the request. |
| Fill every developer slot, leave two items directly Blocked, and let the first assessment fail to produce a valid handoff. | Recovery still starts. The other blocker gets the next turn. The first returns with its previous outcome when its retry is due. A confirmed transition removes each item from recovery. Once both clear, empty polls launch no recovery agent. |
| Publish three independent Ready items with three free slots while one unrelated recovery check is slow. Repeat a notification and drop another. | Delivered notifications wake the scheduler immediately. The fallback scan finds the missed change. Each item gets one worker and the slow check delays none of them. |
| Stop the controller before workspace creation, during launch, and immediately after the worker starts. | A provably unlaunched item can start again. An existing worker is reattached. An ambiguous launch cannot create a second worker. No Git lookup uses a backlog fingerprint. |
| Stop after a merge or decision write but before acknowledgement. Submit the same operation again. | One merge or decision appears in history. The backlog converges on the confirmed result, and the user sees any remaining action for that item. |
| Hold an item lock past its deadline, restart the watchdog and publish a newer successful state before releasing the lock. | One timeout error survives restart. The newer state survives the late write. A second item's deadline is still enforced. |
| Break one identifiable backlog record, then independently make the entire backlog unreadable. | In the first case unrelated items continue. In the second case the board reports one tracker outage, preserves last-known information and resumes admissions when reads recover. |
| Fail the same transient operation across restarts, then authorize a fresh retry after correcting the cause. | The original retry budget is finite across restarts. The new authorized attempt has its own identity. Recent progress shows the original failure and the last recovery result; the item detail agrees. |
| Return `usageLimitExceeded` during Codex preparation while other work is eligible. Wake and restart the controller inside the cooldown, then let a probe fail and another succeed. | No new Codex worker starts during either cooldown. Each expiry permits one probe, even with concurrent invitations to launch. Quota deferral preserves pending work and its retry allowance. Successful completion resumes ordinary scheduling. |

## Blocked recovery after an answered timeout

On November 16 the Inspect AI pilot had a saved instruction to reconcile a timed-out update and resume its existing assignment. Reconciliation identified a broken assignment binding. The next assessment saw an empty list of unfinished prerequisites and proposed Queued. The provider rejected the write. A timer scheduled another attempt.

The harness owns dependency routing. When the tracker identifies a valid unfinished prerequisite, the harness publishes Queued directly. Every assessment therefore chooses among the remaining exits. A model or custom adapter returning Queued must receive correction before any write. Use the existing two-assessment allowance and previous failure detail. A second unsuccessful assessment leads to the existing decision handoff. Preserve confirmed answers, dirty work and revision checks. Include the current reconciliation finding when assessing how to repair the assignment.

Verify both paths. A real unfinished prerequisite produces Waiting without a model call. With no unfinished prerequisite, the saved assignment finding reaches the assessor, an invalid Queued result makes zero provider writes, and a corrected assessment can hand off a runnable repair. Repeated invalid responses must exhaust the existing allowance across a restart.

In the next live attempt the controller published Ready. Its assignment still failed verification because the worker had committed a lifecycle move of its item from the feature queue into the user decision queue. The registered branch and work item were the same. For recovery with an absent checkpoint path and no integration signal, the file provider may follow a committed Git rename on that branch to the unique current file with the same work item ID. Verify both ends of the move. A missing branch, unrelated file, ambiguous identity or unproved relocation retains the hold. This uses the existing verified assignment and ownership checks for resumption and leaves the saved work intact.
