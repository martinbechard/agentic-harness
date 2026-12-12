# Work Item Provider protocol

The scheduler can use a read-only provider to count eligible Ready or Blocked items. A file provider can also identify specific changes that need action. This is the deployed read interface. Access agents revalidate eligibility and prepare worktrees. A configured recovery writer verifies and publishes the recommended status and handoff. The [revised file-backlog design](functional-spec.md#required-behavior-for-reliable-file-backlog-dispatch) moves deterministic preparation and conditional item writes into the file tracker adapter. Existing reader commands keep their read-only contract.

In that design the scheduler records the item, expected backlog version, slot and assignment identity together before requesting preparation. The adapter accepts the same identity on retry and reads back the existing assignment or transition. If the version changed before publication, it returns the current item for reassessment. A launch intent recorded before process creation lets recovery distinguish an untouched reservation from a launch whose outcome needs checking. A successful write followed by a disconnect can be recovered by identity.

## File observer dispatch

When `evidence_dispatch: true`, the file observer receives `action: dispatch_events` with `epic`, `outside`, `excluded`, `paths` and `layout`. Return a list under `dispatch_events`. Each row contains three nonempty strings identifying the action, its target and the version of the relevant evidence. For example:

```json
{"dispatch_events":[["ready","item-42","candidate-v3"]]}
```

Use `ready` for selection, `merge` for an integration handoff, `unblock` for a blocker, `reconcile` for an unresolved discrepancy or missing outcome on a specific item, and `epic_check` for checking epic completion. Return an empty list when nothing needs attention. Keep the version stable across unchanged reads and change it when new evidence warrants another attempt. The controller records each distinct row before invoking a role. Keep reporting a current blocker until it clears. Every directly Blocked item, including one with missing blocker details, requires a row. The controller selects due blockers and waits the blocker interval before reassessing an unchanged cause. For a still-current Ready preparation refusal, it first checks for a registered assignment. A matching worker reservation defers the event. A verified binding resumes development without recovery. Only a refusal that takes neither path routes to the same recovery role. Report a dependency validation error on its source item. Dependents are recalculated when that source changes. See the [scheduling modes](functional-spec.md#how-a-change-reaches-the-shared-branch).

For `observe_recovery`, the file provider is authoritative for the current lifecycle, decision record, primary item locator and checkpoint binding. A deterministic observation supplies `primary_locator` with the active item `path` and provider `revision`. It supplies `verified_assignment` only when one checkpoint branch, item path and registered worktree bind the same Work item. That object contains `branch`, `path`, the 40-character branch-tip `commit`, absolute `worktree` and Boolean `unpublished`. `unpublished: true` identifies bytes that the developer must preserve; it does not invalidate the binding. The controller still verifies that the Ready dispatch revision is unchanged, the worktree remains registered, its symbolic branch matches, its current HEAD equals `commit`, and its item path retains the same Work item identity. Unknown top-level observation fields remain forward-compatible. The controller rejects unknown fields in `primary_locator` or `verified_assignment`.

The controller can adopt this binding only after a newly recorded, explicit preparation refusal for the same Ready revision. Legacy exclusions, interrupted checks and items with pending reconciliation do not authorize adoption. A live worker owner prevents the provider read. A changed Ready revision clears the old resume metadata and uses ordinary fresh preparation.

## Ready-count contract

`backlog_harness.work_item_provider.WorkItemProvider` defines:

```python
async def ready_count(
    *, epic: str | None, outside: bool, excluded: list[str]
) -> int:
    ...
```

The implementation is bound to the configured project/provider at startup.
`epic=None` means the whole configured backlog. Otherwise, `outside=False`
selects the epic and `outside=True` selects its complement. `excluded` contains
active work item IDs. Results are nonnegative integers; booleans are invalid.
Implementations must perform no lifecycle writes or agent/model calls.

Before each ready-item selection, if capacity is available, the harness queries
the implementation. Zero skips the access agent until a later poll. A positive
count allows the existing selection call, whose capacity and safety checks remain
in force. No count is cached or used to allocate work. Reads and subsequent
selection are not atomic: the access agent must verify current state again.

A read failure, malformed result, or timeout emits `ready_count_failed` and skips
selection for that poll. It never becomes an empty count or an agent fallback.
Successful reads emit `ready_count` with the count and scope. Both events use the
normal console, JSONL and OTEL path. The default count timeout is 30 seconds.

Omitting `work_item_provider`, or setting `type: agent`, retains agent-based
selection without a count check. This supports providers without an implementation.
Unknown configured types or settings fail configuration validation. Provider
selection is explicit and is never inferred from a Git remote or hosting service.
The same provider configuration is included in every agent request, so selection
and delivery use the configured provider scope. A new implementation implements this method and registers its configuration in
`configured_provider`; no scheduler change is needed.

This gate applies only to **new Ready selection**. Epic completion, integration,
exception updates, explicit human decisions, and already assigned retries/recovery
retain their existing calls. Zero Ready items does not establish epic completion
or absence of work to integrate. A zero count also means the access agent's
selection-time lifecycle reconciliation does not run during that poll; it resumes
when Ready candidates are published. Dependency-state reconciliation still runs through the merge agent at startup,
on its regular interval, and after each published completion, independently of
this Ready count gate. Counts themselves never change lifecycle state.

## Filesystem implementation

The file provider invokes its configured **eligibility observer**, without a shell
or model. The observer must reuse the provider's readiness calculation, including
prerequisites and required series order. Counting stored `Status: Ready` headers is
not an implementation of this contract: such records can be effectively Holding
or Blocked. The harness no longer contains a second Markdown lifecycle parser.

```yaml
work_item_provider:
  type: file
  command:
    - /absolute/path/to/python
    - /absolute/path/to/provider-ready-count.py
  layout: status-field
  paths:
    - backlog/defect-backlog
    - backlog/feature-backlog
    - backlog/analysis-backlog
    - backlog/investigation-backlog
  timeout: 30
```

`command` is required and is a nonempty argument array. Version 0.1.0a56 file
configurations must add this observer command before upgrading; missing commands
fail startup rather than reverting to the incorrect stored-state count.
`layout` and `paths` describe the provider's queues and are passed to the observer.
They default to `status-folders` and `[backlog/ready]`; an observer must reject
layouts it does not support. Paths are relative to the configured project or
absolute. Configure actual active queues, excluding archives and Future Ideas.

The observer runs with the configured project as its current directory and receives
one JSON object on standard input:

```json
{"epic":null,"outside":false,"excluded":[],"paths":["backlog/feature-backlog"],"layout":"status-field"}
```

It writes the count to standard output and exits successfully. For a runner that supplies its state directory in BACKLOG_HARNESS_STATE_DIR, the file tracker also returns awaiting_integration, an optional list of item IDs excluded from this count. The same selection call passes those IDs to the access agent. A successful developer result that still applies to the current item holds it for integration, even when the tracker header still says Ready. A newer actionable item revision or the expiry and recovery of the handoff can release it. The runner accepts older count commands that return the count alone.

```json
{"ready_count":0}
```

Diagnostics go to standard error. Counts must be nonnegative integers, never
booleans. Read or validation failures must exit nonzero; they must not report zero
or fall back to an agent. Timeout/cancellation stops and reaps the command process
group, including helper processes. The observer must not mutate provider records.

The dev-methodology observer and dashboard use the same configured provider
implementation. The provider owns inventory, eligibility, queue and epic scope,
history, source evidence, artifact inspection, decision locators, and questions
recorded in assigned worktrees. Its filesystem implementation owns Markdown and
Git interpretation. The dashboard consumes normalized observations and retains
presentation, runtime telemetry, scheduling controls, and decision submission.
It must not reconstruct provider facts by reading backlog files itself.

The count command remains a small adapter to that implementation; its JSON
contract does not expand to include dashboard details. It counts only eligible
records within the configured queue paths and epic scope, excluding active item
IDs. Thus six stored Ready children waiting for prerequisites yield **zero**,
matching the Ready dashboard metric. Resolving prerequisites includes looking
outside the selection scope; limiting selected paths must not hide predecessor
records. Compare counts for the same scope and observation time: the dashboard
can show a wider inventory than a configured harness selection scope.

Observation capabilities are provider-specific. Supporting this count protocol
alone does not imply dashboard history, artifacts, or decision support. An
unsupported configured dashboard provider must fail clearly, rather than read
filesystem records as a fallback. The GitHub count implementation below does not
by itself provide GitHub dashboard observation capabilities.

Selection still revalidates changing state after a positive count. Priority,
compatibility between items, and final worktree preparation remain with the agent.

## GitHub implementation

```yaml
work_item_provider:
  type: github
  repository: owner/repository
  ready_label: 'Status: Ready'
  executable: gh
  timeout: 30
```

This implementation is for repositories whose Ready state is represented by one
explicit label. It uses the installed, authenticated GitHub CLI to read open issues
with that label, follows every page, excludes pull requests, and returns a unique
issue count. It does not infer a Ready label or read GitHub Projects status fields.
For a Projects-based workflow without a matching implementation, use `type: agent`.
An epic is an exact milestone title. Active IDs can be issue numbers, `#number`,
`owner/repository#number`, or issue URLs. The access agent must use that same
repository, label, milestone convention, and one of these identity forms.

The implementation uses the documented [repository issues endpoint](https://docs.github.com/en/rest/issues/issues#list-repository-issues)
and [GitHub CLI pagination](https://cli.github.com/manual/gh_api).
Authentication, rate-limit, command, and response errors defer selection. The CLI
process is killed and reaped when the count is cancelled or times out. No live
GitHub project is required for the automated tests, and those tests do not establish
live account access.

## Publishing a recovery recommendation

File trackers can configure `work_item_provider.recovery_command` as a separate executable and argument list. For a targeted blocker, the runner sends `observe_recovery` with the item ID. For an epic-scoped run, both observation and publication include the selected epic. Observation reports `in_scope` and the writer checks membership again before committing. The result identifies its path, status, file revision and scheduling revision. It can include the display title, a current scheduling issue and known unfinished prerequisites. A scheduling issue requires the scheduling revision it describes. The optional resumed and handoff-confirmed fields are booleans. A resumed move must name a valid exit from Blocked. Malformed observations leave recovery pending for a fresh read. An exact matching scheduling issue permits recovery of a Ready or Queued item whose dependencies are invalid. A valid unfinished dependency can be queued directly. The access agent reads that record and returns `next_status` and `work_item_update` as specified in [UC-016](functional-spec.md#uc-016-recheck-blocked-work).

A Keep assessment includes the next technical check in `work_item_update.instructions`. The controller records this result locally. It sends no provider write for Keep. Assessment, publication and replay use the [named recovery pass limit](functional-spec.md#recovery-progress-guarantee).

The runner sends `apply_recovery` with the same item ID, observed revision and proposal. The tracker validates eligibility and the revision under its write lock, commits only the affected record and any required series link, and returns the confirmed state and outcome. A changed source revision returns the current state and a stale flag. The runner discards that proposal and observes again. A null update changes only lifecycle metadata. The ordinary observer discovers Ready work and review candidates from the published state. Existing read-only count commands keep their original interface. When a tracker lacks a recovery command, the access adapter writes the proposed change and a separate reader verifies it. On that read, supply the expected proposal and require a confirmed status plus `handoff_confirmed: true` for the requested additions and the handoff the new state needs.

For a provider-managed write, persist the supplied `recovery_update_id` with the change. An independent read with that ID returns `current_update` only when the latest relevant tracker change belongs to that write. A retained ID from an earlier change does not qualify. Conditional completion of a partial write uses the same ID and adds only missing fields. Publish new instructions before the new status when atomic publication is unavailable.

## Blocked count and recovery

The file tracker's scoped Blocked count may include the matching blocked_items list. Each entry supplies the item's ID, display title and revision. Collect both from the same read across the configured queues, including items marked Blocked in place. With this list the runner starts recovery directly, without an agent call to rediscover the items. For older count-only commands the usual access-agent lookup remains available. A count that disagrees with a supplied list is a read failure.

Implement `blocked_count(*, epic, excluded) -> int` alongside `ready_count`.
In a status-field backlog, count each directly Blocked item once. This includes a stored Ready or Waiting item whose own invalid dependencies or series index prevent dispatch. For such an item the named selection returns the same issue and item version as event-based recovery. An item waiting only for a prerequisite remains Queued. Holding, User Action Required and terminal items are outside the recovery count. Counts are read-only;
a positive count triggers a named inventory when the command lacks per-item discovery. A count cannot confirm an individual transition.
An epic restricts the count to that epic; null covers all configured queues.
There is no outside-epic recovery pass. Active and pending retry IDs are excluded.

File observers receive the following request on the same command's standard input:

```json
{"action":"blocked_count","epic":null,"outside":false,"excluded":[],"paths":["backlog/blocked"],"layout":"status-folders"}
```

Return only `{"blocked_count": N}` with a nonnegative integer. Requests without
`action` retain the existing Ready contract. The `paths` in a Blocked request come
from optional `blocked_paths`, defaulting to `paths` for status-field layouts and
`["backlog/blocked"]` for status-folders. Use existing active queues. The harness
never parses work item files or substitutes an access agent after observer errors.
Upgrade existing Ready-only commands before relying on blocked recovery.

GitHub uses paginated issue identities, exclusions, versions and milestone scope from its configured `blocked_label`. The same read supplies the count and the names. Agent-only trackers enumerate named blockers directly. Provider-managed writes receive one observed revision and recommendation and are checked with a separate read.
The harness does not infer that label from `ready_label`. Missing configuration is
a count error, not an empty queue. File counts and GitHub issue reads use `work_item_provider.timeout`. The agent-only `blocked_items` call uses the access and recovery timeouts.

## Waiting lifecycle

Waiting (displayed as Queued) includes direct and indirect dependents of a Blocked prerequisite. Recovery runs on the prerequisite. Waiting is excluded from both
Ready and Blocked counts. No `waiting_count` operation or additional observer
command is needed. The merge agent reconciles Waiting items even if Ready counts
stay zero, and promotes only those with all dependencies authoritatively Completed.
Use the provider's Waiting folder, status field, or label convention. Dependencies
outside the selected queue/epic and in completed archives still require lookup.
Agents migrate dependency-only Ready or legacy Blocked items; read-only observers
must never perform that migration. Invalid dependencies and genuine blockers stay
Blocked for periodic recovery. Existing observers/providers must support this
state distinction; harness tests do not establish compatibility with a separately
installed provider implementation.
