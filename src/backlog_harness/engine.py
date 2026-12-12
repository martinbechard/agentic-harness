"""Only dispatch policy lives here; agents own provider and delivery conventions."""

import asyncio
import json
import subprocess
import time
import uuid
from dataclasses import dataclass
from functools import partial
from pathlib import Path

from .checkpoint import validate_handoff
from .codex_circuit import CodexDeferred, CodexUsageLimit
from .work_item_provider import FileWorkItemProvider
from .worker_owner import AssignmentOccupied, group_alive

_UNVERIFIED_READY = (
    "The provider could not verify a conditional Ready assignment. "
    "Root inspection is required before launching this item."
)


class ReadyOfferChanged(Exception):
    """The provider no longer offers the observed Ready revision."""


class PreparationDeclined(Exception):
    """The access agent finished without assigning its requested item."""


@dataclass(frozen=True)
class Item:
    id: str
    worktree: str
    branch: str

    def __post_init__(self):
        if not all(isinstance(v, str) and v.strip() for v in (self.id, self.worktree, self.branch)):
            raise ValueError("Item requires an ID, worktree, and branch")
        if not Path(self.worktree).is_absolute():
            raise ValueError("Item worktree must be absolute")


@dataclass(frozen=True)
class Outcome:
    status: str
    transient: bool = False
    detail: str = ""
    handoff: dict | None = None


@dataclass(frozen=True)
class Checkpoint:
    revision: str
    next_action: str
    handoff: dict | None = None


@dataclass(frozen=True)
class RegisteredResume:
    """Authority and preservation rules for one verified registered assignment."""

    primary_locator: str
    ready_revision: str
    checkpoint_path: str
    checkpoint_tip: str
    preserve_dirty_work: bool = True
    preserve_outstanding_gates: bool = True


def branch_revision(item):
    def git(*args):
        return subprocess.run(
            ["git", "-C", item.worktree, *args],
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        ).stdout.strip()

    try:
        if git("symbolic-ref", "--short", "HEAD") != item.branch:
            return None
        root, revision = git("rev-parse", "--show-toplevel", "HEAD").rsplit("\n", 1)
        if Path(root).resolve() != Path(item.worktree).resolve():
            return None
        return revision
    except (OSError, subprocess.SubprocessError, ValueError, RuntimeError):
        return None


@dataclass(frozen=True)
class CheckAssignment:
    reason: str


@dataclass
class Attempt:
    item: Item
    task: asyncio.Task
    agent: object = None
    reported_blocked: bool = False
    worker_stopped: bool = False
    restored_invocation: str | None = None
    restored_pid: int | None = None


class Harness:
    def __init__(
        self,
        access,
        launch,
        merge,
        emit,
        *,
        capacity=1,
        timeout=3600,
        poll_interval=10,
        merge_interval=60,
        merge_timeout=3600,
        heartbeat_interval=10,
        epic=None,
        scheduling_revision=0,
        scheduling_request_id=None,
        work_item_provider=None,
        provider_timeout=30,
        blocked_interval=900,
        unblock_timeout=3600,
        receipts=None,
        manual_recovery=False,
    ):
        if (
            type(capacity) is not int
            or not 1 <= capacity <= 8
            or type(scheduling_revision) is not int
            or scheduling_revision < 0
            or any(
                type(v) not in (int, float) or not 0 < v < float("inf")
                for v in (
                    timeout,
                    poll_interval,
                    merge_interval,
                    merge_timeout,
                    heartbeat_interval,
                    provider_timeout,
                    blocked_interval,
                    unblock_timeout,
                )
            )
        ):
            raise ValueError(
                "Capacity must be an integer from 1 through 8; scheduling revision must be a "
                "nonnegative integer; intervals must be positive finite numbers"
            )
        self.access, self.launch, self.merge, self.emit = access, launch, merge, emit
        self.capacity, self.timeout = capacity, timeout
        self.poll_interval, self.merge_interval = poll_interval, merge_interval
        self.merge_timeout = merge_timeout
        self.heartbeat_interval = heartbeat_interval
        if type(manual_recovery) is not bool or (manual_recovery and receipts is None):
            raise ValueError("Manual recovery requires evidence dispatch")
        self.manual_recovery = manual_recovery
        self.receipts = receipts
        self.recovery_store = receipts
        if receipts is None and hasattr(access, "blocked_items"):
            from .dispatch_receipts import DispatchReceipts

            self.recovery_store = DispatchReceipts.for_named_recovery(access.config["state"], False)
        self.stopping = False
        self.budget_waits = {}
        self.preparing = {}
        self.registered_checks = {}
        self.registered_retry_at = {}
        self.assigned_revisions = {}
        self.merge_job = None
        self.merging_item = None
        self.recovery_job = None
        self.outages = self.recovery_store.open_outages() if self.recovery_store else set()
        self.recovering_item = None
        self.epic = epic
        self.work_item_provider = work_item_provider
        self.provider_timeout = provider_timeout
        self.blocked_interval, self.unblock_timeout = blocked_interval, unblock_timeout
        self.scheduling_revision = scheduling_revision
        self.scheduling_request_id = scheduling_request_id
        self.scheduling_lock = asyncio.Lock()
        self.active = {}
        self.pending = []
        self.pending_ready_offers = {}
        self.retries = {}
        self.paused = False
        self.complete = False
        self.wake = asyncio.Event()
        self.merge_requested = asyncio.Event()
        self.blocked_reported = asyncio.Event()
        self.blocked_retry_delay = None
        self._publish_scheduling_context()

    def scheduling(self):
        """Return the current user-selected work-item admission context."""
        return {
            "capacity": self.capacity,
            "mode": "solo" if self.capacity == 1 else "parallel",
            "revision": self.scheduling_revision,
            "request_id": self.scheduling_request_id,
        }

    def codex_delayed(self, role):
        check = getattr(self.access, "codex_delayed", None)
        return check is not None and check(role)

    def spending_held(self, item):
        check = getattr(self.access, "spending_held", None)
        return check is not None and check(item)

    def _publish_scheduling_context(self):
        update = getattr(self.access, "set_scheduling", None)
        if update is not None:
            update(self.scheduling())

    async def set_capacity(self, capacity, revision, request_id, persist):
        """Persist and apply one validated scheduling choice without cancelling active work."""
        if type(capacity) is not int or not 1 <= capacity <= 8:
            raise ValueError("Capacity must be an integer from 1 through 8")
        if type(revision) is not int or revision != self.scheduling_revision + 1:
            raise ValueError("Scheduling revision must advance by one")
        if not isinstance(request_id, str) or not request_id:
            raise ValueError("Scheduling request identity must be nonempty text")
        async with self.scheduling_lock:
            previous = self.capacity
            persist()
            self.capacity = capacity
            self.scheduling_revision = revision
            self.scheduling_request_id = request_id
            self._publish_scheduling_context()
            self.emit(
                "scheduling_changed",
                request_id=request_id,
                previous_capacity=previous,
                selected_capacity=capacity,
                scheduling_mode=self.scheduling()["mode"],
                scheduling_revision=revision,
                active_item_count=len(self.active),
                scheduling_transition=("draining" if len(self.active) > capacity else "applied"),
            )
            self.wake.set()

    def pause(self):
        self.paused = True
        self.emit("paused")
        self.wake.set()

    def resume(self):
        self.paused = False
        self.emit("resumed")
        self.blocked_reported.set()
        self.wake.set()

    async def provider(self, operation, item, *args):
        """A failed durable assignment check returns to recovery with its identity."""
        method = getattr(self.access, operation)
        while True:
            try:
                result = await asyncio.wait_for(method(item, *args), self.unblock_timeout)
                self.tracker_health("provider_error", item=item.id, step=operation)
                return result
            except (OSError, RuntimeError, ValueError) as exc:
                self.tracker_health(
                    "provider_error",
                    str(exc) or "Tracker check timed out",
                    item=item.id,
                    step=operation,
                )
                if self.recovery_store is not None:
                    raise  # A model-backed write can have succeeded before disconnect.
                await asyncio.sleep(self.poll_interval)

    async def retry(
        self, item, interrupted=False, reason="process stopped without delivery outcome"
    ):
        if self.recovery_store:
            attempt = self.recovery_store.reserve_worker_retry(item.id)
        else:
            count = self.retries.get(item.id, 0)
            attempt = count + 1 if count < 2 else None
            if attempt:
                self.retries[item.id] = attempt
        if attempt:
            self.emit("retry_pending", item=item.id, retry=attempt, interrupted=interrupted)
            if self.receipts is not None and not interrupted:
                await asyncio.sleep(min(60, self.poll_interval * (2 ** (attempt - 1))))
            return interrupted
        await self.escalate(item, f"Retry limit exhausted after 2 retries: {reason}")
        return None

    async def escalate(self, item, reason):
        if self.recovery_store:
            # Pending writes exclude just this item from admission, including after restart.
            if not self.recovery_store.saved_write(item.id):
                read_failure = getattr(self.access, "observe_failure", None)
                binding = await self.provider("observe_failure", item) if read_failure else None
                operation = uuid.uuid4().hex
                self.recovery_store.save_write(
                    item.id,
                    self.epic,
                    f"Failed assignment {operation}",
                    operation,
                    {"failed_assignment": item.__dict__, "reason": reason, "binding": binding},
                )
            if item.id in self.active:
                self.active[item.id].reported_blocked = True
            self.blocked_reported.set()
            self.wake.set()
            return
        while True:
            try:
                result = await self.access.escalate(item, reason)
                self.tracker_health("provider_error", item=item.id, step="escalate")
                self.retries.pop(item.id, None)
                self.emit("failure_escalation", item=item.id, reason=reason, **result)
                return
            except (OSError, RuntimeError, ValueError) as exc:
                self.tracker_health("provider_error", str(exc), item=item.id, step="escalate")
                await asyncio.sleep(self.poll_interval)

    async def failed(self, item, reason, transient=None):
        if self.manual_recovery:
            return CheckAssignment(reason)
        if self.receipts is not None and transient is False:
            await self.escalate(item, f"Nontransient failure: {reason}")
            return None
        command = getattr(self.access, "failure_question_command", None)
        if command and command():
            if self.recovery_store is None:
                raise ValueError("File assignment failure requires a recovery journal")
            packet = await self.provider("assess_assignment_failure", item, reason)
            if packet is None:
                self.emit("failure_record_superseded", item=item.id)
                return None
            operation = uuid.uuid4().hex
            self.recovery_store.save_write(
                item.id,
                self.epic,
                operation,
                operation,
                {"assignment_failure": packet, "transient_override": transient},
            )
            self.blocked_reported.set()
            self.wake.set()
            return None
        classified = await self.provider("failure", item, reason)
        if classified is None:
            self.emit("failure_record_superseded", item=item.id)
            return None
        retryable = classified if transient is None else transient
        if retryable:
            return await self.retry(item, reason=reason)
        await self.escalate(item, f"Nontransient failure: {reason}")
        return None

    def finish_delivery_attempt(self, item, state):
        self.retries.pop(item.id, None)
        if self.recovery_store:
            if state == "blocked":
                self.recovery_store.clear_worker_retries(item.id)
            else:
                self.recovery_store.end_recovery(item.id)

    async def stopped_without_result(self, item, reason, *, timed_out=False):
        if self.manual_recovery:
            return CheckAssignment(reason)
        read_status = getattr(self.work_item_provider, "item_status", None)
        state = None
        if read_status is not None:
            try:
                state = await asyncio.wait_for(read_status(item.id), self.provider_timeout)
            except (OSError, ValueError, RuntimeError, TimeoutError) as exc:
                self.emit("status_read_failed", item=item.id, detail=str(exc))
        if state is None:
            state = await self.provider("status", item)
        state = state.lower().replace("-", "_").replace(" ", "_")
        if state in {
            "blocked",
            "waiting",
            "queued",
            "awaiting_review",
            "user_action_required",
            "holding",
            "awaiting_acceptance",
            "completed",
            "accepted",
            "abandoned",
            "superseded",
        }:
            self.active[item.id].reported_blocked = state == "blocked"
            self.finish_delivery_attempt(item, state)
        elif state == "running" and not timed_out:
            agent = self.active[item.id].agent
            self.emit(
                "interrupted",
                role="development",
                item=item.id,
                invocation=getattr(agent, "id", None),
                reason="process_stopped_without_result",
            )
            return await self.retry(item, interrupted=True)
        else:
            return await self.failed(item, reason)
        self.emit("published_handoff", item=item.id, state=state, reason=reason)
        return None

    def accept_checkpoint(
        self, item, base, detail, handoff=None, *, invocation=None, reattached=False
    ):
        revision, _, next_action = detail.partition(" ")
        if (
            not base
            or revision == base
            or not next_action.strip()
            or branch_revision(item) != revision
        ):
            return CheckAssignment(f"Unverified checkpoint on {item.branch}: {revision}")
        try:
            validate_handoff(handoff, item.worktree, revision)
        except (ValueError, OSError, subprocess.SubprocessError) as exc:
            return CheckAssignment(f"Unverified checkpoint handoff: {exc}")
        receipt = {
            "version": 1,
            "invocation": invocation,
            "next_action": next_action,
            "handoff": handoff,
        }
        if not self.receipts.record_checkpoint(item.id, revision, receipt):
            if (
                reattached
                and invocation
                and self.receipts.finished(("checkpoint", item.id, revision)) == json.dumps(receipt)
            ):
                return Checkpoint(revision, next_action, handoff)
            return CheckAssignment(f"Repeated checkpoint on {item.branch}: {revision}")
        self.emit("checkpoint", item=item.id, revision=revision, **receipt)
        return Checkpoint(revision, next_action, handoff)

    async def deliver(self, item, interrupted, *, retry=None):
        agent = None
        try:
            try:
                base = (
                    retry[2]["candidate"]
                    if retry
                    else (branch_revision(item) if self.receipts is not None else None)
                )
                if isinstance(interrupted, Checkpoint) and base != interrupted.revision:
                    return CheckAssignment(f"Checkout moved after {interrupted.revision}")
                launch_options = {}
                if retry:
                    launch_options["retry_admission"] = (
                        retry[2],
                        partial(self.check_assignment_retry, item, *retry),
                    )
                agent = await self.launch(item, interrupted, **launch_options)
                if agent is None:
                    return None
            except AssignmentOccupied as exc:
                return exc
            except CodexDeferred as exc:
                if self.manual_recovery:
                    revision = self.assigned_revisions.get(item.id)
                    event = (
                        ("ready", item.id, revision)
                        if revision
                        else ("reconcile", item.id, "Development admission refused")
                    )
                    self.request_intervention(event, str(exc))
                    return None
                return interrupted
            except (OSError, RuntimeError, ValueError) as exc:
                if retry:
                    self.recovery_store.finish(retry[0], str(exc), recheck_in=self.poll_interval)
                    self.emit("failure_retry_launch_error", item=item.id, detail=str(exc))
                    return None
                return await self.failed(item, f"launch failed: {exc}")
            self.active[item.id].agent = agent
            identity = {
                "item": item.id,
                "role": "development",
                "invocation": getattr(agent, "id", None),
            }
            self.emit("dispatched", **identity, interrupted=interrupted is True)
            try:
                # Shield preserves the wait task until kill has reaped the process.
                timed_out = False
                waiter = asyncio.create_task(agent.wait())
                try:
                    outcome = await asyncio.wait_for(asyncio.shield(waiter), self.timeout)
                except TimeoutError:
                    self.emit(
                        "development_timeout",
                        **identity,
                        timeout_seconds=self.timeout,
                        outcome="unknown",
                    )
                    await agent.kill()
                    await waiter
                    timed_out = True
                    outcome = None
                finally:
                    if not waiter.done():
                        await agent.kill()
                        await waiter
            except CodexUsageLimit:
                raise
            except (OSError, RuntimeError, ValueError) as exc:
                if retry and not self.confirm_retry_launch(item, retry[1], agent):
                    return None
                return await self.failed(item, f"execution failed: {exc}")
            if retry and not self.confirm_retry_launch(item, retry[1], agent):
                return None
            if outcome is None:
                reason = (
                    "timeout: outcome unknown"
                    if timed_out
                    else "process stopped without delivery outcome"
                )
                return await self.stopped_without_result(item, reason, timed_out=timed_out)
            self.active[item.id].reported_blocked = outcome.status == "blocked"
            self.emit("outcome", **identity, status=outcome.status)
            if outcome.status == "success":
                self.finish_delivery_attempt(item, outcome.status)
                if self.recovery_store is not None:
                    self.recovery_store.enqueue(("merge", item.id, agent.id))
                if self.receipts is None:
                    self.merge_requested.set()
            elif outcome.status == "checkpoint" and self.receipts is not None:
                return self.accept_checkpoint(
                    item, base, outcome.detail, outcome.handoff, invocation=identity["invocation"]
                )
            elif outcome.status == "failed":
                return await self.failed(item, outcome.detail, outcome.transient)
            elif outcome.status not in {"user_action_required", "waiting", "blocked"}:
                return await self.failed(item, "invalid outcome", transient=False)
            elif self.receipts is not None:
                read_status = getattr(self.work_item_provider, "item_status", None)
                if read_status is not None:
                    try:
                        state = await asyncio.wait_for(read_status(item.id), self.provider_timeout)
                    except (OSError, ValueError, RuntimeError, TimeoutError) as exc:
                        self.emit("status_read_failed", item=item.id, detail=str(exc))
                    else:
                        if state == outcome.status:
                            self.finish_delivery_attempt(item, state)
                            return None
                return CheckAssignment(agent.id)
            elif (
                outcome.status == "user_action_required"
                and self.recovery_store is not None
                and getattr(agent, "question_binding", None)
            ):
                return CheckAssignment(agent.id)
            elif self.recovery_store and self.recovery_store.has_recovery(item.id):
                # A later, unrelated blocker needs its own allowance once this handoff is confirmed.
                try:
                    read_status = getattr(self.work_item_provider, "item_status", None)
                    state = (
                        await asyncio.wait_for(read_status(item.id), self.provider_timeout)
                        if read_status
                        else None
                    )
                    if state is None:
                        record = await asyncio.wait_for(
                            self.access.read_recovery(item.id), self.unblock_timeout
                        )
                        state = record["state"].lower().replace(" ", "_")
                except (OSError, RuntimeError, ValueError, TimeoutError) as exc:
                    self.emit("status_read_failed", item=item.id, detail=str(exc))
                else:
                    if state == "blocked" or state == outcome.status:
                        self.active[item.id].reported_blocked = state == "blocked"
                        self.finish_delivery_attempt(item, state)
            return None
        except (CodexDeferred, CodexUsageLimit) as exc:
            reference = getattr(agent, "id", None) or item.branch
            return CheckAssignment(f"Check the handoff for {reference}: {exc}.")
        except asyncio.CancelledError:
            if agent is not None:
                await agent.kill()
                if self.receipts is not None:
                    self.receipts.stopped(item.id)
                if hasattr(self.access, "release_worker"):
                    self.access.release_worker(agent.id)
            raise
        finally:
            if agent is not None:
                await agent.kill()
                self.active[item.id].worker_stopped = True
            self.wake.set()

    def confirm_retry_launch(self, item, operation, agent):
        # Exec may return before the supervisor claims the reserved worker row.
        ownership = getattr(self.access, "worker_ownership", None)
        if ownership is not None:
            owner = ownership(item=item.id)
            if not owner or owner[0] != agent.id or not owner[4]:
                return False
        self.recovery_store.finish_write(item.id, operation)
        return True

    async def check_assignment_retry(self, item, event, operation, packet):
        try:
            reply = await asyncio.wait_for(
                self.access.assignment_failure_request(packet), self.unblock_timeout
            )
            moved = not reply.get("stale") and branch_revision(item) != packet["candidate"]
        except (OSError, RuntimeError, ValueError, TimeoutError) as exc:
            detail = str(exc) or "Retry admission check timed out"
            self.recovery_store.finish(event, detail, recheck_in=self.poll_interval, failed=True)
            self.tracker_health("provider_error", detail, item=item.id, step=packet["action"])
            return False
        self.tracker_health("provider_error", item=item.id, step=packet["action"])
        if reply.get("stale") or moved:
            self.recovery_store.finish_write(item.id, operation)
            self.recovery_store.finish(event, "Retry assignment superseded")
            self.emit("failure_retry_superseded", item=item.id)
            return False
        if self.paused or len(self.active) + len(self.preparing) > self.capacity:
            self.recovery_store.finish(
                event, "Retry admission deferred", recheck_in=self.poll_interval
            )
            return False
        self.recovery_store.finish(event, reply["detail"], recheck_in=self.poll_interval)
        return True

    def dispatch(self, item, interrupted=False, *, retry=None):
        task = asyncio.create_task(
            self.deliver(item, interrupted, retry=retry)
            if retry
            else self.deliver(item, interrupted)
        )
        self.active[item.id] = Attempt(item, task)

    def reap(self):
        for key, attempt in list(self.active.items()):
            if attempt.task.done():
                del self.active[key]
                invocation = attempt.restored_invocation or getattr(attempt.agent, "id", None)
                if attempt.reported_blocked:
                    self.blocked_reported.set()
                self.finish_attempt(key, attempt)
                if invocation and hasattr(self.access, "release_worker"):
                    self.access.release_worker(invocation)

    def finish_attempt(self, key, attempt):
        try:
            result = attempt.task.result()
        except (OSError, RuntimeError, ValueError) as exc:
            if self.recovery_store is None:
                raise
            reason = f"Interrupted delivery on {attempt.item.branch}: {exc}"
            if self.receipts is not None and attempt.worker_stopped:
                self.receipts.check_stopped_assignment(
                    key, self.assigned_revisions.pop(key, None), reason
                )
            else:
                if self.receipts is None:
                    invocation = (
                        attempt.restored_invocation
                        or getattr(attempt.agent, "id", None)
                        or uuid.uuid4().hex
                    )
                    reason = f"{reason} (assignment {invocation})"
                self.recovery_store.enqueue(("reconcile", key, reason))
            self.blocked_reported.set()
            self.emit("delivery_requires_reconciliation", level="ERROR", item=key, detail=str(exc))
            return
        if isinstance(result, AssignmentOccupied):
            self.emit("assignment_occupied", item=key, detail=str(result))
            return
        if isinstance(result, CheckAssignment):
            if self.receipts is None:
                self.recovery_store.enqueue(("reconcile", key, result.reason))
                self.blocked_reported.set()
                return
            self.receipts.check_stopped_assignment(
                key, self.assigned_revisions.pop(key, None), result.reason
            )
        elif result is not None:
            self.pending.append((attempt.item, result))
        elif self.receipts is not None:
            self.assigned_revisions.pop(key, None)
            self.receipts.release_assignment(key)

    def uses_conditional_ready(self):
        provider = self.work_item_provider
        return (
            isinstance(provider, FileWorkItemProvider)
            and provider.layout == "status-field"
            and bool(provider.state and provider.recovery_command)
        )

    async def file_dispatch_offers(self, outside, excluded):
        watches = self.receipts.reconciliation_watches() if self.receipts is not None else {}
        return await asyncio.wait_for(
            self.work_item_provider.dispatch_events(
                epic=self.epic,
                outside=outside,
                excluded=excluded,
                **({"watches": watches} if watches else {}),
            ),
            self.provider_timeout,
        )

    async def verify_ready_offer(self, event, outside, excluded, binding=None):
        """Refresh eligibility for the exact event before using its assignment authority."""
        provider = self.work_item_provider
        if not (
            self.uses_conditional_ready()
            or (
                self.receipts is not None
                and isinstance(provider, FileWorkItemProvider)
                and provider.layout == "status-field"
            )
        ):
            return
        events = await self.file_dispatch_offers(outside, excluded)
        if list(event) not in events:
            raise ReadyOfferChanged("The provider no longer offers this Ready revision.")
        if binding is not None:
            current = await asyncio.wait_for(
                provider.prepare_ready_assignment(event[1], event[2], binding=binding),
                self.provider_timeout,
            )
            if current != binding:
                raise ReadyOfferChanged("The prepared workspace or provider locator changed.")

    async def fill(self, outside=False, event=None):
        if self.codex_delayed("access"):
            raise CodexDeferred("Codex usage limit cooldown is active")
        async with self.scheduling_lock:
            requested_room = self.capacity - len(self.active)
            scheduling = self.scheduling()
        if requested_room <= 0:
            return
        excluded = list(self.active) + [item.id for item, _ in self.pending]
        if self.recovery_store:
            excluded.extend(row[1] for row in self.recovery_store.pending_writes())
            if self.receipts is None:
                excluded.extend(self.recovery_store.review_items())
                excluded.extend(
                    item
                    for item, _, _ in self.recovery_store.ready_handoffs()
                    if event is None or item != event[1]
                )
        if self.recovering_item and self.recovering_item not in excluded:
            excluded.append(self.recovering_item)
        if self.work_item_provider is not None and event is None:
            try:
                scope = {"epic": self.epic, "outside": outside, "excluded": excluded}
                if isinstance(self.work_item_provider, FileWorkItemProvider):
                    count, awaiting = await asyncio.wait_for(
                        self.work_item_provider.ready_selection(**scope), self.provider_timeout
                    )
                    excluded.extend(awaiting)
                else:
                    count = await asyncio.wait_for(
                        self.work_item_provider.ready_count(**scope), self.provider_timeout
                    )
                if type(count) is not int or count < 0:
                    raise ValueError("Work Item Provider ready count must be a nonnegative integer")
                conditional_selection = self.receipts is None and self.uses_conditional_ready()
                offers = (
                    await self.file_dispatch_offers(outside, excluded)
                    if conditional_selection and count > 0
                    else []
                )
            except (OSError, RuntimeError, ValueError, TimeoutError) as exc:
                self.tracker_health(
                    "ready_count_failed",
                    str(exc) or "Work Item Provider count timed out",
                    outside=outside,
                )
                return
            self.tracker_health("ready_count_failed", outside=outside)
            self.emit("ready_count", count=count, epic=self.epic, outside=outside)
            if count == 0 or self.paused:
                return
            if conditional_selection:
                assigned = 0
                for offer in offers:
                    if assigned >= requested_room or self.paused:
                        break
                    if offer[0] != "ready":
                        continue
                    try:
                        assigned += bool(await self.fill(outside=outside, event=offer))
                    except (
                        ReadyOfferChanged,
                        PreparationDeclined,
                        OSError,
                        RuntimeError,
                        ValueError,
                        TimeoutError,
                    ) as exc:
                        self.emit(
                            "dispatch_result",
                            action="ready",
                            item=offer[1],
                            detail="excluded",
                            reason=str(exc) or "Preparation timed out.",
                        )
                return bool(assigned)
        if event:
            requested_room = 1
            await self.verify_ready_offer(event, outside, excluded)
        prepared = None
        provider = self.work_item_provider
        if event and self.uses_conditional_ready():
            if self.receipts is not None:
                self.receipts.mark_ready_preparation(event, native=True)
            prepared = await asyncio.wait_for(
                provider.prepare_ready_assignment(event[1], event[2]), self.provider_timeout
            )
            if prepared["status"] == "stale":
                raise ReadyOfferChanged(
                    "Workspace preparation requires a fresh provider Ready offer."
                )
        binding = prepared if prepared and prepared["status"] == "prepared" else None
        if binding:
            items = [Item(**prepared["item"])]
        else:
            if self.manual_recovery:
                raise PreparationDeclined(_UNVERIFIED_READY)
            if prepared and self.receipts is not None:
                self.receipts.mark_ready_preparation(event, native=False)
            items = await self.access.ready(
                requested_room,
                self.epic,
                outside,
                excluded,
                scheduling=scheduling,
                **({"target": event[1]} if event else {}),
            )
        if event and any(item.id != event[1] for item in items):
            raise ValueError("Access returned work outside the observed item")
        # Validate the full response before starting anything from it.
        if len(items) > requested_room or len({i.id for i in items}) != len(items):
            raise ValueError("Provider returned excess or duplicate ready items")
        # Recheck ownership and capacity together after concurrent preparation.
        async with self.scheduling_lock:
            if event and items:
                await self.verify_ready_offer(event, outside, excluded, binding)
            reserved = [attempt.item for attempt in self.active.values()]
            reserved.extend(item for item, _ in self.pending)
            worktrees = {Path(item.worktree).resolve() for item in reserved}
            unconfirmed = (
                {row[1] for row in self.recovery_store.pending_writes()}
                if self.recovery_store
                else set()
            )
            if self.recovery_store and self.receipts is None:
                unconfirmed.update(self.recovery_store.review_items())
                unconfirmed.update(
                    key
                    for key, _, _ in self.recovery_store.ready_handoffs()
                    if event is None or key != event[1]
                )
            for item in items:
                path = Path(item.worktree).resolve()
                if (
                    item.id in excluded
                    or item.id == self.recovering_item
                    or item.id in unconfirmed
                    or any(existing.id == item.id for existing in reserved)
                    or path in worktrees
                ):
                    raise ValueError("Provider returned an active item or shared worktree")
                worktrees.add(path)
            if self.receipts is not None and event and items:
                self.receipts.assigned(
                    event,
                    items[0],
                    supersede_ready_refusal=_UNVERIFIED_READY
                    if self.manual_recovery and binding
                    else None,
                )
                self.assigned_revisions[items[0].id] = event[2]
            if self.paused:
                if event and items:
                    self.pending.append((items[0], False))
                    self.pending_ready_offers[items[0].id] = (event, outside, binding)
                return bool(items)
            room = max(0, self.capacity - len(self.active))
            dispatchable, deferred = items[:room], items[room:]
            for item in dispatchable:
                self.dispatch(item)
            if deferred:
                if event:
                    self.pending.append((deferred[0], False))
                    self.pending_ready_offers[deferred[0].id] = (event, outside, binding)
                self.emit(
                    "prepared_items_deferred",
                    items=[item.id for item in deferred],
                    selected_capacity=self.capacity,
                    active_item_count=len(self.active),
                )
        if not items:
            self.emit("no_ready_items", epic=self.epic, outside=outside)
        return bool(items)

    def waiting_for_budget(self, item, reason):
        """Wait for a fresh observation without ever granting admission ourselves."""
        if not reason:
            self.budget_waits.pop(item, None)
            return False
        prefix = f"Budget held for {item}: "
        if reason not in {
            prefix + "Canonical item changed after accounting observation",
            prefix + "unaccounted_admission",
        }:
            return False
        started = self.budget_waits.setdefault(item, time.monotonic())
        return time.monotonic() - started < 60

    async def evidence_cycle(self, outside=False):
        excluded = list(self.active) + list(self.preparing) + [item.id for item, _ in self.pending]
        if self.merge_job is not None and self.merge_job.done():
            self.merge_job.result()
            self.merge_job = None
            self.merging_item = None
        if self.merging_item is not None:
            excluded.append(self.merging_item)
        if self.recovering_item is not None:
            excluded.append(self.recovering_item)
        pending = self.receipts.pending_writes()
        in_scope = self.receipts.pending_writes(self.epic) if self.epic else pending
        watches = self.receipts.reconciliation_watches()
        try:
            events = await asyncio.wait_for(
                self.work_item_provider.dispatch_events(
                    epic=self.epic,
                    outside=outside,
                    excluded=excluded,
                    **({"watches": watches} if watches else {}),
                ),
                self.provider_timeout,
            )
        except (OSError, RuntimeError, ValueError, TimeoutError) as exc:
            if outside or not in_scope:
                raise
            self.tracker_health(
                "dispatch_observer_failed", str(exc) or "Dispatch observation timed out"
            )
            events = []
        else:
            self.tracker_health("dispatch_observer_failed")
        self.emit("dispatch_observation", events=len(events), outside=outside)
        # Turn a declined preparation into recovery only while this exact Ready
        # revision is still offered. This also adopts exclusions from older runs.
        unconfirmed = {item for _, item, _ in pending}
        allowed_writes = set(in_scope) if not outside else set()
        checking = self.receipts.stopped_assignment_checks()
        events = [event for event in events if event[1] not in unconfirmed]
        if not outside:
            events.extend(in_scope)
        events = [tuple(event) for event in events]
        registered = {}
        if not outside and isinstance(self.work_item_provider, FileWorkItemProvider):
            # A completed lookup is usable only after this fresh provider observation.
            offered = set(events)
            for event, task in list(self.registered_checks.items()):
                if task.cancelled() or (event not in offered and task.done()):
                    del self.registered_checks[event]
                elif event not in offered and not task.cancelling():
                    # Keep draining tasks in the bound until provider cleanup has finished.
                    task.cancel()
            self.registered_retry_at = {
                event: due for event, due in self.registered_retry_at.items() if event in offered
            }
            reviews = self.receipts.review_items()
            for event in list(events):
                if event[0] != "ready" or event[1] in reviews or event[1] in unconfirmed:
                    continue
                record = self._registered_resume(event)
                if record is not None:
                    registered[event] = record
            events = [event for event in events if event not in registered]
        events = self.receipts.route_declined(events)
        if outside:
            events = [event for event in events if event[0] != "unblock"]
        queue = list(dict.fromkeys([*self.receipts.pending_handoffs(), *events, *registered]))
        for event in self.receipts.recovery_order(queue):
            event = tuple(event)
            action, target, evidence = event
            if self.paused or self.complete:
                return
            if self.manual_recovery and action in {"reconcile", "unblock"}:
                self.request_intervention(event, evidence)
                continue
            if any(
                item == target
                and (self.manual_recovery or reason.startswith("Budget held for "))
                and not (
                    action == held_action == "ready"
                    and reason == _UNVERIFIED_READY
                    and held_revision != evidence
                )
                for held_action, item, held_revision, reason in self.receipts.manual_interventions()
            ):
                continue
            if target in unconfirmed:
                if tuple(event) not in allowed_writes:
                    continue
            elif target in checking and tuple(event) != checking[target]:
                continue
            if target in self.active or target in self.preparing or target in excluded:
                continue
            if self.spending_held(target):
                request_budget = getattr(self.access, "request_item_budget", None)
                if action == "ready" and request_budget is not None:
                    try:
                        result = await asyncio.wait_for(
                            request_budget(target, evidence), self.provider_timeout
                        )
                        if result:
                            self.emit("item_budget_requested", item=target, state=result["state"])
                            continue
                    except (OSError, RuntimeError, ValueError, TimeoutError) as exc:
                        self.emit("dispatch_error", action=action, item=target, detail=str(exc))
                hold_reason = getattr(self.access, "item_budget_hold_reason", None)
                reason = hold_reason(target) if hold_reason else None
                if reason and not self.waiting_for_budget(target, reason):
                    self.request_intervention(event, reason)
                continue
            self.budget_waits.pop(target, None)
            if action == "ready" and len(self.active) + len(self.preparing) >= self.capacity:
                continue
            if event in registered:
                if registered[event] is not False and not self.codex_delayed("development"):
                    self._dispatch_registered_resume(event, registered[event])
                continue
            if (
                action in ("unblock", "reconcile", "epic_check")
                and self.recovering_item is not None
            ):
                continue
            if action == "merge" and self.merge_job is not None:
                continue
            if action == "epic_check" and (
                in_scope or self.active or self.preparing or self.merge_job is not None
            ):
                continue
            if action == "epic_check" and self.receipts.finished(event) == "complete":
                self.complete = True
                return
            if action == "ready":
                # Only resume an assignment our controller terminated and reaped,
                # and only while the provider still offers the identical Ready revision.
                saved = self.receipts.stopped_workspace(event)
                if saved and self.manual_recovery:
                    self.request_intervention(
                        event, "Stopped workspace requires explicit root resumption"
                    )
                    continue
                if saved:
                    if self.codex_delayed("development"):
                        continue
                    branch, _, worktree = saved.partition(" ")
                    item = Item(target, worktree, branch)
                    if not branch_revision(item):
                        reason = (
                            f"Could not verify branch {branch} in the saved workspace {worktree}."
                        )
                    else:
                        reserved = [a.item for a in self.active.values()]
                        reserved.extend(other for other, _ in self.pending)
                        owner = next(
                            (
                                other
                                for other in reserved
                                if Path(other.worktree).resolve() == Path(worktree).resolve()
                            ),
                            None,
                        )
                        reason = (
                            f"Saved workspace {worktree} belongs to active assignment {owner.id}."
                            if owner
                            else None
                        )
                    if reason:
                        self.receipts.exclude(event, reason)
                        self.emit(
                            "dispatch_result",
                            action=action,
                            item=target,
                            detail="excluded",
                            reason=reason,
                        )
                    elif self.receipts.resume_stopped(event):
                        self.assigned_revisions[target] = evidence
                        self.dispatch(item, interrupted=True)
                    self.wake.set()
                    continue
            if self.codex_delayed("merge" if action == "merge" else "access"):
                continue
            if not self.receipts.start(event):
                continue
            self.emit("evidence_dispatch", action=action, item=target, evidence=evidence)
            if action == "epic_check":
                try:
                    self.complete = await asyncio.wait_for(
                        self.access.epic_complete(self.epic), self.provider_timeout
                    )
                except (CodexDeferred, CodexUsageLimit) as exc:
                    if self.manual_recovery:
                        self.request_intervention(event, str(exc))
                        continue
                    self.receipts.defer_codex(event)
                    continue
                except (OSError, RuntimeError, ValueError, TimeoutError) as exc:
                    detail = str(exc) or "Epic completion check timed out"
                    if self.manual_recovery:
                        self.request_intervention(event, detail)
                        continue
                    self.tracker_health("epic_check_failed", detail)
                    self.receipts.finish(event, detail, recheck_in=self.poll_interval)
                    continue
                self.tracker_health("epic_check_failed")
                detail = "complete" if self.complete else "open"
            elif action in ("reconcile", "unblock"):
                self.recovering_item = target
                self.recovery_job = asyncio.create_task(self.recover_evidence(event))
                self.wake.set()
                return
            elif action == "merge":
                self.merging_item = target
                self.merge_job = asyncio.create_task(self.integrate_evidence(event))
                self.wake.set()
                return
            else:
                self.preparing[target] = asyncio.create_task(self.prepare_item(event, outside))
                continue
            self.receipts.finish(event, detail)
            self.emit("dispatch_result", action=action, item=target, detail=detail)
            # Re-read authoritative eligibility after a potentially mutating operation.
            self.wake.set()
            return

    def _worker_ownership(self, *, item=None, workspace=None):
        query = getattr(self.access, "worker_ownership", None)
        return query(item=item, workspace=workspace) if query else None

    async def _check_registered_assignment(self, event):
        try:
            return await asyncio.wait_for(
                self.work_item_provider.registered_assignment(event[1], event[2]),
                self.provider_timeout,
            )
        except (OSError, RuntimeError, ValueError, TimeoutError, subprocess.SubprocessError) as exc:
            self.tracker_health(
                "assignment_observation_failed",
                str(exc) or "Observation timed out",
                item=event[1],
                step="resume",
            )
            return False
        finally:
            self.wake.set()

    def _registered_resume(self, event):
        """Revalidate one durable resume or adopt one confirmed preparation refusal."""
        if self.manual_recovery:
            if (
                self.receipts.has_preparation_refusal(event)
                or self.receipts.registered_resume(event) is not None
            ):
                self.request_intervention(
                    event, "Saved preparation requires explicit root resumption"
                )
                return False
            return None
        stored = self.receipts.registered_resume(event)
        if stored is not None and not self.receipts.registered_resume_due(event):
            return None
        if stored is None and not self.receipts.has_preparation_refusal(event):
            return None
        task = self.registered_checks.get(event)
        if self._worker_ownership(item=event[1]):
            if task is not None:
                if task.done():
                    del self.registered_checks[event]
                elif not task.cancelling():
                    task.cancel()
            return False
        if task is None:
            if asyncio.get_running_loop().time() < self.registered_retry_at.get(event, 0):
                return False
            # Validation slots are independent of developer capacity and never queue without bound.
            if len(self.registered_checks) >= 8:
                return False
            self.registered_checks[event] = asyncio.create_task(
                self._check_registered_assignment(event)
            )
            return False
        if not task.done():
            return False
        del self.registered_checks[event]
        current = task.result()
        if current is False:
            self.registered_retry_at[event] = asyncio.get_running_loop().time() + self.poll_interval
            return False
        self.tracker_health("assignment_observation_failed", item=event[1], step="resume")
        if current is None:
            if stored is not None:
                self.receipts.reject_registered_resume(
                    event, "The registered assignment no longer verifies."
                )
            return None
        if stored is not None:
            if current != stored:
                self.receipts.reject_registered_resume(
                    event, "The registered assignment binding changed."
                )
                return None
            return stored
        if not self.receipts.register_resume(event, current):
            return False
        return current

    def _dispatch_registered_resume(self, event, record):
        """Apply admission guards before launching one registered assignment."""
        try:
            item = Item(**record["binding"])
            resume = RegisteredResume(**record["payload"])
        except (KeyError, TypeError, ValueError):
            self.receipts.reject_registered_resume(event, "The saved assignment is invalid.")
            return False
        if self.paused or len(self.active) + len(self.preparing) >= self.capacity:
            return False
        unavailable = {row[1] for row in self.receipts.pending_writes()}
        unavailable.update(self.receipts.review_items())
        reserved = [attempt.item for attempt in self.active.values()]
        reserved.extend(other for other, _ in self.pending)
        workspace = Path(item.worktree).resolve()
        if (
            item.id in unavailable
            or item.id == self.recovering_item
            or item.id == self.merging_item
            or any(other.id == item.id for other in reserved)
            or any(Path(other.worktree).resolve() == workspace for other in reserved)
            or self._worker_ownership(workspace=item.worktree)
        ):
            return False
        if not self.receipts.activate_registered_resume(event, item):
            return False
        self.assigned_revisions[item.id] = event[2]
        self.dispatch(item, resume)
        self.emit(
            "registered_assignment_resumed",
            item=item.id,
            revision=resume.ready_revision,
            locator=resume.primary_locator,
        )
        return True

    async def prepare_item(self, event, outside):
        action, target, evidence = event
        try:
            if not await self.fill(outside=outside, event=event):
                raise PreparationDeclined("No assignment was returned.")
        except ReadyOfferChanged as exc:
            self.receipts.finish(event, str(exc), recheck_in=self.poll_interval)
            self.emit(
                "dispatch_result", action=action, item=target, detail="stale", reason=str(exc)
            )
        except CodexDeferred as exc:
            if self.manual_recovery:
                self.request_intervention(event, str(exc))
                return
            self.receipts.defer_codex(event)
        except PreparationDeclined as exc:
            if self.manual_recovery:
                self.request_intervention(event, str(exc))
                return
            self.receipts.preparation_refused(event, str(exc))
            self.emit(
                "dispatch_result", action=action, item=target, detail="excluded", reason=str(exc)
            )
        except (OSError, RuntimeError, ValueError, TimeoutError) as exc:
            if self.manual_recovery:
                self.request_intervention(event, str(exc))
                return
            self.receipts.check_stopped_assignment(
                target, evidence, f"Interrupted preparation {evidence}: {exc}"
            )
            self.emit("dispatch_error", action=action, item=target, detail=str(exc))
        finally:
            self.preparing.pop(target, None)
            self.wake.set()

    def confirm_assignment_check(self, target):
        self.tracker_health("dispatch_error", item=target, step="reconcile")
        for operation in ("status", "failure"):
            self.tracker_health("provider_error", item=target, step=operation)

    async def record_assignment_failure(self, event, operation, saved):
        _, target, _ = event
        packet = saved["assignment_failure"]
        reply = await asyncio.wait_for(
            self.access.assignment_failure_request(packet), self.unblock_timeout
        )
        self.tracker_health("provider_error", item=target, step=packet["action"])
        if reply.get("stale"):
            self.recovery_store.finish_write(target, operation)
            self.recovery_store.finish(event, reply["detail"])
            self.emit("failure_record_superseded", item=target)
            return
        binding = {key: packet[key] for key in ("item_id", "branch", "candidate", "worktree")}
        binding.update(action="check_assignment_retry", revision=reply["revision"])
        retryable = saved["transient_override"]
        if retryable is None:
            retryable = reply["transient"]
        attempt = (
            self.recovery_store.reserve_assignment_retry(target, operation, saved, binding)
            if retryable
            else None
        )
        if attempt:
            delay = min(60, self.poll_interval * (2 ** (attempt - 1)))
            self.recovery_store.finish(event, reply["detail"], recheck_in=delay)
            self.emit("retry_pending", item=target, retry=attempt, interrupted=False)
            return
        reason = "Retry limit exhausted after 2 retries" if retryable else "Nontransient failure"
        self.recovery_store.replace_write(
            target,
            operation,
            {
                "failed_assignment": Item(target, packet["worktree"], packet["branch"]).__dict__,
                "reason": f"{reason}: {packet['reason']}",
                "binding": {key: binding[key] for key in ("candidate", "revision")},
            },
        )
        self.recovery_store.finish(event, reply["detail"])

    async def recover_evidence(self, event):
        action, target, evidence = event
        bounded = action == "unblock" and hasattr(self.access, "blocked_items")
        saved = self.recovery_store.saved_write(target) if action == "unblock" else None
        escalation = saved[1] if saved and "failed_assignment" in saved[1] else None
        stopped_check = (
            action == "reconcile"
            and self.recovery_store.stopped_assignment_checks().get(target) == event
        )
        try:
            if saved and "assignment_failure" in saved[1]:
                await self.record_assignment_failure(event, *saved)
                return True
            if saved and "assignment_retry" in saved[1]:
                packet = saved[1]["assignment_retry"]
                item = Item(target, packet["worktree"], packet["branch"])
                if (
                    self.paused
                    or len(self.active) + len(self.preparing) >= self.capacity
                    or target in self.active
                    or target == self.merging_item
                    or any(
                        Path(a.item.worktree).resolve() == Path(item.worktree)
                        for a in self.active.values()
                    )
                    or self._worker_ownership(item=target)
                    or self._worker_ownership(workspace=item.worktree)
                ):
                    self.recovery_store.finish(
                        event, "Retry admission deferred", recheck_in=self.poll_interval
                    )
                    return False
                self.dispatch(item, retry=(event, saved[0], packet))
                return True
            if action == "reconcile":
                # Restart may uncover a handoff whose item has since closed.
                read_status = getattr(self.work_item_provider, "item_status", None)
                if read_status is not None:
                    state = await asyncio.wait_for(read_status(target), self.provider_timeout)
                    if state in {
                        "awaiting_acceptance",
                        "completed",
                        "accepted",
                        "abandoned",
                        "superseded",
                    }:
                        detail = f"Already {state}"
                        self.recovery_store.finish_reconciliation(event, detail)
                        self.confirm_assignment_check(target)
                        self.emit("dispatch_result", action=action, item=target, detail=detail)
                        return
                check = self.access.reconcile(target, evidence)
            elif escalation:
                binding = (
                    {"binding": escalation.get("binding"), "replay": True}
                    if hasattr(self.access, "observe_failure")
                    else {}
                )
                check = self.access.escalate(
                    Item(**escalation["failed_assignment"]), escalation["reason"], **binding
                )
            else:
                previous = self.recovery_store.previous_assessment(event)
                check = self.access.unblock(
                    epic=self.epic,
                    excluded=list(self.active),
                    target=target,
                    evidence=evidence,
                    **({"previous_assessment": previous} if previous else {}),
                    **(
                        {
                            "decision_due": self.recovery_store.decision_due,
                            "recovery_store": self.recovery_store,
                        }
                        if bounded
                        else {}
                    ),
                )
            result = await asyncio.wait_for(check, self.unblock_timeout)
            if escalation:
                if result.get("status") not in {
                    "user_action_required",
                    "superseded",
                } or not result.get("detail"):
                    raise ValueError("The tracker did not confirm the failed assignment handoff")
                self.tracker_health("provider_error", item=target, step="escalate")
                confirmed = result["status"] == "user_action_required"
                self.recovery_store.finish_write(
                    target,
                    saved[0],
                    {"recovery_state": "User Action Required"} if confirmed else None,
                )
                self.emit("failure_escalation", item=target, reason=escalation["reason"], **result)
            detail = result.get("detail") or result["status"]
            retry_delay = (
                min(self.poll_interval, self.blocked_interval)
                if result["status"] == "failed"
                else self.blocked_interval
            )
            if action == "reconcile" and (
                result["status"] != "failed" or (stopped_check and not result.get("retry_question"))
            ):
                self.recovery_store.finish_reconciliation(event, detail)
                if result["status"] != "failed":
                    self.confirm_assignment_check(target)
            else:
                handoff = result.get("recovery_state") or result.get("retry_ready_revision")
                self.recovery_store.finish(
                    event,
                    detail,
                    recheck_in=None if handoff else retry_delay,
                    failed=result["status"] == "failed",
                    retry_ready_revision=result.get("retry_ready_revision"),
                )
            if result.get("recovery_state") in {
                "Waiting",
                "Awaiting Review",
                "User Action Required",
            }:
                self.recovery_store.end_recovery(target)
            if action == "unblock" and self.receipts is None and bounded:
                if result.get("schedule_ready"):
                    self.recovery_store.ready_handoff(target, self.epic, result["schedule_ready"])
                else:
                    self.recovery_store.clear_handoff(target)
            self.emit("dispatch_result", action=action, item=target, detail=detail)
            return result["status"] != "failed"
        except (CodexDeferred, CodexUsageLimit):
            self.recovery_store.defer_codex(event)
            return False
        except (OSError, RuntimeError, ValueError, TimeoutError) as exc:
            detail = str(exc) or "timed out"
            if stopped_check:
                self.recovery_store.finish_reconciliation(event, detail)
            else:
                delay = min(self.poll_interval, self.blocked_interval)
                if escalation:
                    # Fast polling must not spend all four passes on the same
                    # unavailable provider before other assignments can start.
                    delay = max(1.0, delay)
                self.recovery_store.finish(event, detail, recheck_in=delay, failed=True)
            if saved and "assignment_failure" in saved[1]:
                self.tracker_health(
                    "provider_error", detail, item=target, step="record_assignment_failure"
                )
            elif escalation:
                self.tracker_health("provider_error", detail, item=target, step="escalate")
            elif action == "reconcile":
                self.tracker_health("dispatch_error", detail, item=target, step=action)
            elif not bounded or self.recovery_store.report_recovery_error(target):
                self.emit(
                    "dispatch_error", level="ERROR", action=action, item=target, detail=detail
                )
            return False
        finally:
            if self.recovering_item == target:
                self.recovering_item = None
            self.wake.set()

    async def integrate_evidence(self, event):
        _, target, evidence = event
        try:
            # A recovered receipt may outlive an authoritative delivery or closure.
            read_status = getattr(self.work_item_provider, "item_status", None)
            if read_status is not None:
                try:
                    state = await asyncio.wait_for(read_status(target), self.provider_timeout)
                except (OSError, RuntimeError, ValueError, TimeoutError) as exc:
                    detail = str(exc) or "Integration status read failed"
                    self.tracker_health("provider_error", detail, item=target, step="merge")
                    self.recovery_store.finish(event, detail, recheck_in=self.poll_interval)
                    return
                self.tracker_health("provider_error", item=target, step="merge")
                if state in {
                    "awaiting_acceptance",
                    "completed",
                    "accepted",
                    "abandoned",
                    "superseded",
                }:
                    detail = f"Already {state}"
                    self.recovery_store.finish_integration(event, detail)
                    self.emit("dispatch_result", action="merge", item=target, detail=detail)
                    return
            agent = await self.merge(target=target, evidence=evidence)
            try:
                result = await asyncio.wait_for(agent.wait(), self.merge_timeout)
                detail = result.status if result else "unknown"
            finally:
                await agent.kill()
            if self.manual_recovery and (result is None or result.status != "success"):
                self.request_intervention(
                    event, "Integration result requires inspection: " + detail
                )
                return
            if result is None:
                # Missing transport output leaves delivery unconfirmed. The merge owner
                # must inspect its retained candidate and receipts before retrying.
                self.recovery_store.finish(
                    event, "Integration result missing", recheck_in=self.poll_interval
                )
            else:
                self.recovery_store.finish_integration(
                    event,
                    detail,
                    None if detail == "success" else f"Integration {detail}: {evidence}",
                )
        except CodexDeferred as exc:
            if self.manual_recovery:
                self.request_intervention(event, str(exc))
                return
            self.recovery_store.defer_codex(event)
        except (OSError, RuntimeError, ValueError, TimeoutError) as exc:
            if self.manual_recovery:
                self.request_intervention(event, str(exc) or "Integration interrupted")
                return
            self.emit("merge_error", item=target, detail=str(exc))
            self.recovery_store.finish(
                event, str(exc) or "Integration interrupted", recheck_in=self.poll_interval
            )
        finally:
            self.blocked_reported.set()
            self.wake.set()

    async def cycle(self):
        self.reap()
        if self.paused or self.complete:
            return
        async with self.scheduling_lock:
            while (
                self.pending
                and len(self.active) < self.capacity
                and not self.codex_delayed("development")
            ):
                interventions = (
                    {
                        item
                        for _, item, _, reason in self.receipts.manual_interventions()
                        if self.manual_recovery or reason.startswith("Budget held for ")
                    }
                    if self.receipts is not None
                    else set()
                )
                available = None
                for index, (item, _) in enumerate(self.pending):
                    if item.id in interventions:
                        continue
                    if not self.spending_held(item.id):
                        self.budget_waits.pop(item.id, None)
                        available = index
                        break
                    hold_reason = getattr(self.access, "item_budget_hold_reason", None)
                    reason = hold_reason(item.id) if hold_reason else None
                    revision = self.assigned_revisions.get(item.id)
                    if (
                        reason
                        and revision
                        and self.receipts is not None
                        and not self.waiting_for_budget(item.id, reason)
                    ):
                        self.request_intervention(("ready", item.id, revision), reason)
                if available is None:
                    break
                item, interrupted = self.pending[available]
                offer = self.pending_ready_offers.get(item.id)
                if offer:
                    event, outside, binding = offer
                    try:
                        await self.verify_ready_offer(event, outside, list(self.active), binding)
                    except ReadyOfferChanged as exc:
                        self.pending.pop(available)
                        del self.pending_ready_offers[item.id]
                        self.assigned_revisions.pop(item.id, None)
                        if self.receipts is not None:
                            self.receipts.finish(event, str(exc), recheck_in=self.poll_interval)
                        self.emit(
                            "dispatch_result",
                            action="ready",
                            item=item.id,
                            detail="stale",
                            reason=str(exc),
                        )
                        continue
                    except (OSError, RuntimeError, ValueError, TimeoutError) as exc:
                        self.emit("dispatch_error", action="ready", item=item.id, detail=str(exc))
                        break
                    if self.paused:
                        break
                    del self.pending_ready_offers[item.id]
                item, interrupted = self.pending.pop(available)
                if self.receipts is not None and item.id in self.assigned_revisions:
                    event = ("ready", item.id, self.assigned_revisions[item.id])
                    self.receipts.assigned(event, item)
                self.dispatch(item, interrupted)
            full = len(self.active) >= self.capacity
        if full and self.receipts is None:
            return
        if self.receipts is None and self.codex_delayed("access"):
            return
        if (
            self.receipts is None
            and self.epic
            and not (
                self.recovery_store
                and (
                    self.recovery_store.pending_writes(self.epic)
                    or self.recovery_store.review_items()
                    or self.recovery_store.ready_handoffs(self.epic)
                )
            )
            and await self.access.epic_complete(self.epic)
        ):
            self.complete = True
            self.emit("epic_complete", epic=self.epic)
            return
        if self.receipts is not None:
            await self.evidence_cycle()
            if self.epic and not self.paused:
                await self.evidence_cycle(outside=True)
            return
        if self.recovery_store:
            for item, revision, reason in self.recovery_store.ready_handoffs(self.epic):
                if self.paused or len(self.active) >= self.capacity:
                    break
                if reason or item == self.recovering_item or item in self.active:
                    continue
                # Reserve before the external call. A restart checks its outcome first.
                self.preparing[item] = asyncio.current_task()
                self.recovery_store.prepare_handoff(
                    item, revision, "Preparation was interrupted before confirmation."
                )
                try:
                    if not await self.fill(event=("ready", item, revision)):
                        raise PreparationDeclined("No assignment was returned.")
                except ReadyOfferChanged as exc:
                    self.recovery_store.clear_handoff(item)
                    self.emit(
                        "dispatch_result",
                        action="ready",
                        item=item,
                        detail="excluded",
                        reason=str(exc),
                    )
                except CodexDeferred:
                    self.recovery_store.prepare_handoff(item, revision, None)
                except (
                    PreparationDeclined,
                    OSError,
                    RuntimeError,
                    ValueError,
                    TimeoutError,
                ) as exc:
                    self.recovery_store.prepare_handoff(
                        item, revision, str(exc) or "Preparation timed out."
                    )
                    self.blocked_reported.set()
                else:
                    self.recovery_store.clear_handoff(item)
                finally:
                    self.preparing.pop(item, None)
        await self.fill()
        if self.epic and not self.paused:
            await self.fill(outside=True)

    def request_intervention(self, event, reason):
        self.receipts.manual_intervention(event, reason)
        self.tracker_health("recovery_required", reason, item=event[1], step=event[0])

    def tracker_health(self, operation, message=None, *, item=None, step=None, outside=False):
        key = operation if item is None else f"{operation}/{step}/{item}"
        if operation == "ready_count_failed" and outside:
            key += "/outside"
        if message is None:
            if key in self.outages:
                self.outages.remove(key)
                if self.recovery_store:
                    self.recovery_store.set_outage(key, False)
            return
        if key not in self.outages:
            count_queries = {
                "ready_count_failed",
                "ready_count_failed/outside",
                "blocked_count_failed",
            }
            same_inventory_outage = key in count_queries and not self.outages.isdisjoint(
                count_queries
            )
            self.outages.add(key)
            if self.recovery_store:
                self.recovery_store.set_outage(key, True)
            if same_inventory_outage:
                return
            fields = {"item": item, "operation": step} if item is not None else {}
            if operation == "ready_count_failed":
                fields.update(epic=self.epic, outside=outside)
            self.emit(operation, level="ERROR", detail=message, **fields)

    async def check_blocked(self, previous_count=None):
        self.blocked_retry_delay = None
        if self.paused or self.complete:
            return
        if self.codex_delayed("access"):
            return False
        excluded = list(self.active) + [item.id for item, _ in self.pending]
        provider = self.work_item_provider or self.access
        named = self.recovery_store is not None and hasattr(self.access, "blocked_items")
        pending = self.recovery_store.pending_writes(self.epic) if named else []
        if named:
            writing = {row[1] for row in pending}
            pending.extend(
                event
                for event in self.recovery_store.pending_assignment_checks()
                if event[1] not in writing
            )
            allowed_recovery = set(pending)
            pending.extend(
                ("unblock", item, f"Preparation declined for Ready revision {revision}: {reason}")
                for item, revision, reason in self.recovery_store.ready_handoffs(self.epic)
                if reason and item not in writing and item not in self.preparing
            )
        rows = None
        try:
            if named and isinstance(provider, FileWorkItemProvider):
                count, rows = await asyncio.wait_for(
                    provider.blocked_selection(epic=self.epic, excluded=excluded),
                    self.provider_timeout,
                )
            elif named and hasattr(provider, "blocked_items"):
                rows = await asyncio.wait_for(
                    provider.blocked_items(epic=self.epic, excluded=excluded),
                    self.unblock_timeout if provider is self.access else self.provider_timeout,
                )
                count = len(rows)
            else:
                count = await asyncio.wait_for(
                    provider.blocked_count(epic=self.epic, excluded=excluded), self.provider_timeout
                )
            if type(count) is not int or count < 0:
                raise ValueError("Work Item Provider blocked count must be a nonnegative integer")
        except (OSError, RuntimeError, ValueError, TimeoutError) as exc:
            self.tracker_health("blocked_count_failed", str(exc) or "Count timed out")
            if not pending:
                return False
            count = None
        else:
            self.tracker_health("blocked_count_failed")
            self.emit("blocked_count", count=count, epic=self.epic)
        if count == 0 and not pending:
            self.tracker_health("unblock_error")
            return
        if (not named and count == previous_count) or self.paused or self.complete:
            return
        try:
            # Snapshot admissions without holding the scheduling lock during agent I/O.
            async with self.scheduling_lock:
                if self.paused or self.complete:
                    return
                excluded = list(self.active) + [item.id for item, _ in self.pending]
            self.emit("unblock_started", count=count, epic=self.epic)
            if named:
                inventory_failed = count is None
                if rows is None and count:
                    try:
                        rows = await asyncio.wait_for(
                            self.access.blocked_items(epic=self.epic, excluded=excluded),
                            self.unblock_timeout,
                        )
                        if (
                            not rows
                            and await asyncio.wait_for(
                                provider.blocked_count(epic=self.epic, excluded=excluded),
                                self.provider_timeout,
                            )
                            != 0
                        ):
                            raise ValueError(
                                "Tracker counted blocked work but supplied no item identities"
                            )
                    except (OSError, RuntimeError, ValueError, TimeoutError) as exc:
                        self.tracker_health(
                            "unblock_error", str(exc) or "Blocked inventory timed out"
                        )
                        inventory_failed = True
                if not inventory_failed:
                    self.tracker_health("unblock_error")
                # A named inventory can settle an older assignment check even if
                # that check is in backoff. The current blocker now owns the work.
                blocked_ids = {row["id"] for row in rows or []}
                for check in list(pending):
                    if check[0] == "reconcile" and check[1] in blocked_ids:
                        self.recovery_store.finish_reconciliation(check, "Tracker confirms Blocked")
                        self.confirm_assignment_check(check[1])
                        pending.remove(check)
                reviews = self.recovery_store.review_items()
                writes = {item for _, item, _ in pending}
                events = [
                    *pending,
                    *(
                        ("unblock", row["id"], row["revision"])
                        for row in rows or []
                        if row["id"] not in writes
                    ),
                ]
                deferred = []
                for event in self.recovery_store.recovery_order(events):
                    if self.paused or self.complete:
                        break
                    if (
                        (event[1] in reviews and tuple(event) not in allowed_recovery)
                        or event[1] in self.preparing
                        or event[1] in self.active
                        or any(item.id == event[1] for item, _ in self.pending)
                    ):
                        continue
                    if self.recovery_store.start(event):
                        self.recovering_item = event[1]
                        if await self.recover_evidence(event) is False:
                            deferred.append(event)
                    else:
                        deferred.append(event)
                if deferred:
                    self.blocked_retry_delay = self.recovery_store.next_retry_delay(deferred)
                return False if inventory_failed else None
            result = await asyncio.wait_for(
                self.access.unblock(epic=self.epic, excluded=excluded), self.unblock_timeout
            )
            self.tracker_health("unblock_error")
            self.emit("unblock_finished", **result)
            self.wake.set()
            return count if result["status"] != "failed" else False
        except (CodexDeferred, CodexUsageLimit):
            return False
        except (OSError, RuntimeError, ValueError, TimeoutError) as exc:
            self.tracker_health("unblock_error", str(exc) or "Unblock timed out")
            return False

    async def blocked_checks(self):
        previous_count = None
        while not self.stopping:
            self.blocked_reported.clear()
            outcome = await self.check_blocked(previous_count)
            if self.stopping:
                return
            previous_count = outcome if type(outcome) is int else None
            if previous_count is None:
                delay = (
                    self.blocked_interval
                    if outcome is None
                    else min(self.poll_interval, self.blocked_interval)
                )
                if self.blocked_retry_delay is not None:
                    delay = min(delay, self.blocked_retry_delay)
                try:
                    await asyncio.wait_for(self.blocked_reported.wait(), delay)
                except TimeoutError:
                    pass

    async def merges(self):
        """One invocation at a time, with a pending completion trigger retained."""
        loop = asyncio.get_running_loop()
        next_scan = loop.time()
        while not self.stopping:
            self.merge_requested.clear()
            handled = set()
            agent = None
            try:
                if self.codex_delayed("merge"):
                    raise CodexDeferred("Codex usage limit cooldown is active")
                excluded = (
                    [row[1] for row in self.recovery_store.pending_writes()]
                    if self.recovery_store
                    else []
                )
                excluded.extend(
                    key
                    for key, attempt in self.active.items()
                    if attempt.restored_invocation and not attempt.worker_stopped
                )
                if self.recovery_store:
                    for event in self.recovery_store.pending_handoffs():
                        if (
                            event[0] != "merge"
                            or event[1] in excluded
                            or not self.recovery_store.start(event)
                        ):
                            continue
                        await self.integrate_evidence(event)
                        handled.add(event[1])
                    excluded.extend(self.recovery_store.review_items() | handled)
                if not handled or loop.time() >= next_scan:
                    agent = await self.merge(**({"excluded": excluded} if excluded else {}))
                    self.emit("merge_started")
                    result = await asyncio.wait_for(agent.wait(), self.merge_timeout)
                    self.emit("merge_finished", outcome=result.status if result else "unknown")
                    next_scan = loop.time() + self.merge_interval
            except (CodexDeferred, CodexUsageLimit):
                next_scan = loop.time() + min(self.poll_interval, self.merge_interval)
            except (OSError, RuntimeError, ValueError, TimeoutError) as exc:
                next_scan = loop.time() + self.merge_interval
                self.emit("merge_error", detail=str(exc))
            finally:
                if agent is not None:
                    await agent.kill()
                # A merge pass can publish Ready dependents, even after a partial failure.
                self.wake.set()
            if self.stopping or (
                self.complete and not self.active and not self.merge_requested.is_set()
            ):
                return
            try:
                await asyncio.wait_for(self.merge_requested.wait(), max(0, next_scan - loop.time()))
            except TimeoutError:
                pass

    async def schedule(self, merger):
        while not self.stopping:
            self.wake.clear()
            try:
                await self.cycle()
                if not self.paused:
                    self.tracker_health("dispatch_error")
            except (CodexDeferred, CodexUsageLimit):
                pass
            except (OSError, RuntimeError, ValueError) as exc:
                self.tracker_health("dispatch_error", str(exc) or "Dispatch observation timed out")
            if self.stopping or (self.complete and not self.active):
                break
            try:
                await asyncio.wait_for(self.wake.wait(), self.poll_interval)
            except TimeoutError:
                pass
        if merger is not None and not self.stopping:
            self.merge_requested.set()
            await merger

    def heartbeat(self):
        active_count = len(self.active)
        scheduling = self.scheduling()
        invocations = getattr(self.access, "running_invocations", list)()
        invocations.extend(
            {
                "invocation": a.restored_invocation,
                "role": "development",
                "item": a.item.id,
                "pid": a.restored_pid,
            }
            for a in self.active.values()
            if a.restored_invocation and a.restored_pid
        )
        self.emit(
            "heartbeat",
            monitoring_status="paused"
            if self.paused
            else "active"
            if self.active or invocations
            else "idle",
            interval_seconds=self.heartbeat_interval,
            active_items=[
                {
                    "item": key,
                    "invocation": attempt.restored_invocation or getattr(attempt.agent, "id", None),
                }
                for key, attempt in self.active.items()
            ],
            active_invocations=invocations,
            scheduling_revision=self.scheduling_revision,
            scheduling_request_id=self.scheduling_request_id,
            scheduling_mode=scheduling["mode"],
            selected_capacity=self.capacity,
            effective_capacity=self.capacity,
            active_item_count=active_count,
            scheduling_transition=("draining" if active_count > self.capacity else "applied"),
        )

    async def observe_restored_worker(self, item, invocation, pid):
        try:
            denied = False
            spending_stopped = False
            while True:
                stop = getattr(self.access, "stop_restored_spending", None)
                if stop is not None and not spending_stopped:
                    spending_stopped = stop(item, invocation, pid)
                try:
                    if not group_alive(pid):
                        break
                    denied = False
                except PermissionError:
                    if not denied:
                        self.emit(
                            "worker_observation_unavailable",
                            level="ERROR",
                            item=item.id,
                            invocation=invocation,
                            detail="Cannot confirm the worker has stopped. Rechecking.",
                        )
                    denied = True
                await asyncio.sleep(min(1, self.poll_interval))
            self.active[item.id].worker_stopped = True
            if spending_stopped:
                return CheckAssignment(
                    "Spending authorization ended; preserve the saved assignment"
                )
            if self.access.restored_delivery_succeeded(invocation):
                self.recovery_store.enqueue(("merge", item.id, invocation))
                self.merge_requested.set()
                self.emit("delivery_ready_for_integration", item=item.id, invocation=invocation)
                return None
            worker_result = getattr(self.access, "worker_result", None)
            status = worker_result(invocation)[0] if worker_result else None
            if status == "checkpoint" and self.receipts is not None:
                binding = self.access.restored_checkpoint(invocation, item)
                if binding is not None:
                    return self.accept_checkpoint(
                        item, *binding, invocation=invocation, reattached=True
                    )
            if status == "user_action_required":
                return CheckAssignment(invocation)
            reason = f"Check the handoff from interrupted development invocation {invocation}."
            if self.receipts is not None:
                return CheckAssignment(reason)
            return await self.stopped_without_result(item, reason)
        finally:
            self.wake.set()

    async def run(self):
        for invocation, key, workspace, branch, pid in getattr(
            self.access, "restore_workers", list
        )():
            if pid == 0:
                if self.receipts is not None:
                    self.receipts.stopped(key)
                self.access.release_worker(invocation)
                self.emit("unlaunched_assignment_released", item=key, invocation=invocation)
                continue
            item = Item(key, workspace, branch)
            if self.recovery_store is not None and pid:
                saved = self.recovery_store.saved_write(key)
                retry = saved[1].get("assignment_retry") if saved else None
                if retry and retry["branch"] == branch and retry["worktree"] == workspace:
                    # The supervisor registered before the controller could clear the intent.
                    self.recovery_store.finish_write(key, saved[0])
            if self.receipts is not None:
                self.assigned_revisions[key] = self.receipts.assigned_revision(item, workspace)
            task = asyncio.create_task(self.observe_restored_worker(item, invocation, pid))
            self.active[key] = Attempt(item, task, restored_invocation=invocation, restored_pid=pid)
            self.emit("development_reattached", item=key, invocation=invocation, pid=pid)
        if self.recovery_store is not None:
            self.recovery_store.recover(
                self.active, **({"manual_recovery": True} if self.manual_recovery else {})
            )
        merger = asyncio.create_task(self.merges()) if self.receipts is None else None
        scheduler = asyncio.create_task(self.schedule(merger))
        unblocker = asyncio.create_task(self.blocked_checks()) if self.receipts is None else None
        reason = "cancelled"
        try:
            # This is the supervising task, not a detached heartbeat timer. Slow
            # agent I/O yields here; a stalled event loop cannot emit a heartbeat.
            while not scheduler.done():
                if unblocker is not None and unblocker.done():
                    unblocker.result()
                if merger is not None and merger.done():
                    merger.result()
                self.heartbeat()
                await asyncio.wait({scheduler}, timeout=self.heartbeat_interval)
            await scheduler
            reason = "completed"
        except Exception:
            reason = "error"
            raise
        finally:
            self.stopping = True
            self.paused = True
            self.wake.set()
            self.merge_requested.set()
            self.blocked_reported.set()
            self.emit("shutdown_started", reason=reason)
            tasks = [
                scheduler,
                *self.preparing.values(),
                *self.registered_checks.values(),
                *(a.task for a in self.active.values()),
            ]
            tasks.extend(
                t for t in (merger, unblocker, self.merge_job, self.recovery_job) if t is not None
            )
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            self.emit("shutdown_completed", reason=reason)
