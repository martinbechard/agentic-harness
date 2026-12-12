"""Observable scheduling behavior for UC-001 through UC-014."""

import asyncio
from pathlib import Path

import pytest

from backlog_harness.engine import Harness, Item, Outcome, RegisteredResume


class Agent:
    def __init__(self, outcome=None, stopped=False):
        self.result = outcome
        self.stopped = asyncio.Event()
        self.killed = False
        if stopped:
            self.stopped.set()

    async def wait(self):
        await self.stopped.wait()
        return self.result

    async def kill(self):
        self.killed = True
        self.stopped.set()

    def finish(self, result=None):
        self.result = result
        self.stopped.set()


class Access:
    def __init__(self):
        self.items = [Item("one", "/one", "one")]
        self.failures = []
        self.escalated = []
        self.failure_reasons = []
        self.current_status = "running"
        self.transient = True
        self.finished = False
        self.queries = []

    async def ready(self, limit, epic, outside, excluded, scheduling=None):
        self.queries.append((limit, epic, outside, excluded, scheduling))
        result, self.items = self.items[:limit], self.items[limit:]
        return result

    async def status(self, item):
        return self.current_status

    async def failure(self, item, reason):
        self.failures.append(reason)
        return self.transient

    async def blocked_count(self, **kwargs):
        return 0

    async def escalate(self, item, reason):
        self.escalated.append(item.id)
        self.failure_reasons.append(reason)
        return {"status": "user_action_required", "detail": "Which target should be used?"}

    async def epic_complete(self, epic):
        return self.finished


def make(**options):
    access, launched, merged, events = Access(), [], [], []

    async def launch(item, interrupted, *, retry_admission=None):
        if retry_admission is not None and not await retry_admission[1]():
            return None
        agent = Agent()
        launched.append((item, interrupted, agent))
        return agent

    async def merge():
        agent = Agent()
        merged.append(agent)
        return agent

    harness = Harness(
        access, launch, merge, lambda event, **kw: events.append((event, kw)), **options
    )
    return harness, access, launched, merged, events


async def settle(h):
    await asyncio.gather(*(a.task for a in h.active.values()))
    h.reap()


async def started(h):
    await h.cycle()
    await asyncio.sleep(0)


async def checked_cycle(h):
    """Complete background validation, then observe eligibility again before admission."""
    await h.cycle()
    await asyncio.gather(*h.registered_checks.values())
    await h.cycle()
    await asyncio.sleep(0)


def test_success_and_user_action_are_updated_by_development_agent():
    async def scenario():
        for status in ("success", "user_action_required", "waiting", "blocked"):
            h, access, launched, _, _ = make()
            await started(h)
            launched[0][2].finish(Outcome(status))
            await settle(h)
            assert not h.active and not h.pending and not access.failures and not access.escalated
            assert h.merge_requested.is_set() == (status == "success")

    asyncio.run(scenario())


def test_timeout_kills_before_retry_and_limits_to_two_retries():
    async def scenario():
        h, access, launched, _, _ = make(timeout=0.01)
        for _ in range(3):
            await started(h)
            await settle(h)
        assert len(launched) == 3
        assert access.escalated == ["one"]
        assert len(access.failures) == 3
        assert access.failure_reasons == [
            "Retry limit exhausted after 2 retries: timeout: outcome unknown"
        ]
        assert all(a[2].killed for a in launched)

    asyncio.run(scenario())


def test_interrupted_recovery_preserves_workspace_and_waits_for_resume():
    async def scenario():
        h, access, launched, _, _ = make()
        await started(h)
        h.pause()
        launched[0][2].finish()
        await settle(h)
        await h.cycle()
        assert len(launched) == 1
        h.resume()
        await started(h)
        assert launched[1][:2] == (launched[0][0], True)
        launched[1][2].finish(Outcome("success"))
        await settle(h)
        assert not access.failures

    asyncio.run(scenario())


def test_exception_nontransient_escalates_and_transient_retries():
    async def scenario():
        for transient in (False, True):
            h, access, launched, _, _ = make()
            await started(h)
            launched[0][2].finish(Outcome("failed", transient, "exception"))
            await settle(h)
            assert access.failures == ["exception"]
            assert bool(h.pending) == transient
            assert bool(access.escalated) != transient
            if not transient:
                assert access.failure_reasons == ["Nontransient failure: exception"]

    asyncio.run(scenario())


def test_stopped_process_without_running_item_uses_failure_policy():
    async def scenario():
        h, access, launched, _, _ = make()
        access.current_status = "ready"
        access.transient = False
        await started(h)
        launched[0][2].finish()
        await settle(h)
        assert access.escalated == ["one"]

    asyncio.run(scenario())


def test_concurrency_epic_priority_and_outside_capacity():
    async def scenario():
        h, access, launched, _, _ = make(capacity=3, epic="epic")

        async def ready(limit, epic, outside, excluded, scheduling=None):
            access.queries.append((limit, epic, outside, excluded, scheduling))
            return [Item("other", "/other", "other")] if outside else access.items

        access.ready = ready
        await started(h)
        assert [query[:4] for query in access.queries] == [
            (3, "epic", False, []),
            (2, "epic", True, ["one"]),
        ]
        assert all(query[4]["capacity"] == 3 for query in access.queries)
        assert [a[0].id for a in launched] == ["one", "other"]
        for _, _, agent in launched:
            agent.finish(Outcome("success"))
        await settle(h)

    asyncio.run(scenario())


def test_no_ready_items_wait_and_pause_during_provider_query():
    async def scenario():
        h, access, launched, _, events = make()
        access.items = []
        await h.cycle()
        assert not launched and events[-1][0] == "no_ready_items"

        async def ready(*args, **kwargs):
            h.pause()
            return [Item("one", "/one", "one")]

        access.ready = ready
        await h.cycle()
        assert not launched

    asyncio.run(scenario())


def test_capacity_change_during_provider_query_rechecks_room_before_dispatch():
    async def scenario():
        h, access, launched, _, events = make(capacity=3)
        querying = asyncio.Event()
        release = asyncio.Event()
        items = [
            Item("one", "/one", "one"),
            Item("two", "/two", "two"),
            Item("three", "/three", "three"),
        ]

        async def ready(*_args, **_kwargs):
            querying.set()
            await release.wait()
            return items

        access.ready = ready
        cycle = asyncio.create_task(h.cycle())
        await querying.wait()
        await h.set_capacity(1, 1, "request-one", lambda: None)
        release.set()
        await cycle
        await asyncio.sleep(0)

        await asyncio.gather(*h.preparing.values())
        await asyncio.sleep(0)
        assert [item.id for item, _, _ in launched] == ["one"]
        deferred = next(fields for event, fields in events if event == "prepared_items_deferred")
        assert deferred == {
            "items": ["two", "three"],
            "selected_capacity": 1,
            "active_item_count": 1,
        }
        for _, _, agent in launched:
            agent.finish(Outcome("success"))
        await settle(h)

    asyncio.run(scenario())


def test_fill_does_not_query_provider_when_capacity_is_full():
    async def scenario():
        h, access, launched, _, _ = make()
        await started(h)
        assert len(launched) == 1
        query_count = len(access.queries)

        await h.fill()

        assert len(access.queries) == query_count
        launched[0][2].finish(Outcome("success"))
        await settle(h)

    asyncio.run(scenario())


def test_lower_capacity_drains_without_cancelling_active_attempts():
    async def scenario():
        h, access, launched, _, events = make(capacity=2)
        access.items = [Item("one", "/one", "one"), Item("two", "/two", "two")]
        await started(h)
        assert len(launched) == 2

        await h.set_capacity(1, 1, "request-one", lambda: None)
        h.heartbeat()
        heartbeat = [fields for event, fields in events if event == "heartbeat"][-1]
        assert heartbeat["scheduling_mode"] == "solo"
        assert heartbeat["selected_capacity"] == heartbeat["effective_capacity"] == 1
        assert heartbeat["active_item_count"] == 2
        assert heartbeat["scheduling_transition"] == "draining"
        assert heartbeat["scheduling_request_id"] == "request-one"
        assert not any(agent.killed for _, _, agent in launched)

        launched[0][2].finish(Outcome("success"))
        await launched[0][2].wait()
        await asyncio.sleep(0)
        h.reap()
        await h.cycle()
        assert len(launched) == 2
        assert not launched[1][2].killed

        launched[1][2].finish(Outcome("success"))
        await settle(h)

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "args",
    [
        (0, 1, "request"),
        (9, 1, "request"),
        (1, 2, "request"),
        (1, 1, ""),
    ],
)
def test_invalid_live_capacity_change_is_rejected(args):
    async def scenario():
        h, *_ = make()
        with pytest.raises(ValueError):
            await h.set_capacity(*args, lambda: None)

    asyncio.run(scenario())


def test_slow_provider_does_not_delay_development_timeout():
    async def scenario():
        h, access, launched, _, _ = make(capacity=2, timeout=0.02)
        await started(h)
        querying = asyncio.Event()
        release = asyncio.Event()

        async def ready(*args, **kwargs):
            querying.set()
            await release.wait()
            return []

        access.ready = ready
        query = asyncio.create_task(h.cycle())
        await querying.wait()
        await asyncio.wait_for(h.active["one"].task, 0.5)
        assert launched[0][2].killed
        release.set()
        await query

    asyncio.run(scenario())


def test_provider_failure_keeps_item_owned_until_update_succeeds():
    async def scenario():
        h, access, launched, _, events = make(poll_interval=0.001)
        calls = 0

        async def failure(item, reason):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RuntimeError("offline")
            assert "one" in h.active
            return False

        access.failure = failure
        await started(h)
        launched[0][2].finish(Outcome("failed"))
        await settle(h)
        assert access.escalated == ["one"] and calls == 2
        assert any(event == "provider_error" for event, _ in events)

    asyncio.run(scenario())


def test_superseded_failure_does_not_retry_or_escalate():
    async def scenario():
        harness, access, launched, _, events = make()
        access.transient = None
        await started(harness)
        launched[0][2].finish(Outcome("failed", transient=True))
        await settle(harness)
        assert len(launched) == 1
        assert access.escalated == []
        assert ("failure_record_superseded", {"item": "one"}) in events

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "admission", ["current", "tracker-changed", "candidate-changed", "offline"]
)
def test_file_failure_replays_after_restart_and_revalidates_retry(tmp_path, monkeypatch, admission):
    from backlog_harness.dispatch_receipts import DispatchReceipts

    retry_delay = 0.01
    item = Item("one", str(tmp_path), "one")
    candidate = "a" * 40
    tip = candidate
    packet = {
        "action": "record_assignment_failure",
        "item_id": item.id,
        "revision": "observed",
        "branch": item.branch,
        "candidate": candidate,
        "worktree": item.worktree,
        "reason": "Service offline.\nRetain the exact input.",
        "transient": True,
    }
    checks = []
    assessments = []

    async def assess(assignment, reason):
        assessments.append((assignment, reason))
        return packet

    async def request(fields):
        checks.append(dict(fields))
        if fields["action"] == "record_assignment_failure":
            if len(checks) == 1:
                raise OSError("Publication response lost")
            return {"revision": "committed", "transient": True, "detail": "Recorded"}
        if admission == "offline":
            raise OSError("Provider unavailable")
        return {"stale": admission == "tracker-changed", "detail": "Checked"}

    def start():
        receipts = DispatchReceipts(tmp_path)
        harness, access, launched, _, _ = make(receipts=receipts, poll_interval=retry_delay)
        access.failure_question_command = lambda: ["file-provider"]
        access.assess_assignment_failure = assess
        access.assignment_failure_request = request
        return harness, receipts, launched

    async def scenario():
        nonlocal tip
        first, journal, launched = start()
        await first.failed(item, packet["reason"])
        (event,) = journal.pending_writes()
        saved = journal.saved_write(item.id)
        assert not checks and not launched
        assert saved[1]["assignment_failure"] == packet
        assert await first.recover_evidence(event) is False
        assert journal.saved_write(item.id) == saved
        assert checks == [packet]

        second, journal, launched = start()
        journal.recover()
        assert journal.pending_writes() == [event]
        await second.recover_evidence(event)
        (operation, reserved) = journal.saved_write(item.id)
        expected = {key: packet[key] for key in ("item_id", "branch", "candidate", "worktree")}
        expected.update(action="check_assignment_retry", revision="committed")
        assert checks == [packet, packet] and not launched
        assert operation == saved[0]
        assert reserved == {"assignment_retry": expected, "attempt": 1}

        third, journal, launched = start()
        journal.recover()
        if admission == "candidate-changed":
            tip = "b" * 40
        assert await third.recover_evidence(event)
        if admission == "current":
            for _ in range(20):
                if launched:
                    break
                await asyncio.sleep(0)
            assert [assignment for assignment, _, _ in launched] == [item]
            launched[0][2].id = "retry-invocation"
            launched[0][2].finish(Outcome("success"))
        await settle(third)
        assert assessments == [(item, packet["reason"])]
        assert checks == [packet, packet, expected]
        if admission == "offline":
            assert not launched
            assert journal.saved_write(item.id) == (operation, reserved)
        else:
            assert journal.saved_write(item.id) is None
            assert len(launched) == (1 if admission == "current" else 0)

    monkeypatch.setattr("backlog_harness.engine.branch_revision", lambda assignment: tip)
    asyncio.run(scenario())


def test_merge_is_serial_and_completion_trigger_is_retained():
    async def scenario():
        h, _, _, merged, _ = make(merge_interval=10)
        task = asyncio.create_task(h.merges())
        await asyncio.sleep(0)
        h.merge_requested.set()
        await asyncio.sleep(0)
        assert len(merged) == 1
        merged[0].finish(Outcome("success"))
        for _ in range(10):
            await asyncio.sleep(0)
        assert len(merged) == 2
        assert h.wake.is_set()  # Newly Ready dependents need no polling delay.
        h.complete = True
        merged[1].finish(Outcome("success"))
        await task

    asyncio.run(scenario())


def test_epic_completion_drains_outside_work_and_finishes_merge():
    async def scenario():
        h, access, _, _, events = make(epic="done", poll_interval=0.001)
        access.finished = True

        async def merge():
            return Agent(Outcome("success"), stopped=True)

        h.merge = merge
        await asyncio.wait_for(h.run(), 0.5)
        assert h.complete
        assert any(e == "epic_complete" for e, _ in events)

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "items",
    [
        [Item("one", "/one", "one"), Item("one", "/other", "other")],
        [Item("one", "/one", "one"), Item("two", "/one", "two")],
    ],
)
def test_invalid_provider_batch_starts_nothing(items):
    async def scenario():
        h, access, launched, _, _ = make(capacity=2)
        access.items = items
        with pytest.raises(ValueError):
            await h.cycle()
        assert not launched and not h.active

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "options",
    [
        {"capacity": 0},
        {"capacity": 1.5},
        {"timeout": -1},
        {"poll_interval": float("nan")},
        {"heartbeat_interval": 0},
    ],
)
def test_invalid_configuration(options):
    with pytest.raises(ValueError):
        make(**options)


def test_item_requires_stable_identity_and_absolute_workspace():
    with pytest.raises(ValueError):
        Item("", "/one", "main")
    with pytest.raises(ValueError):
        Item("one", str(Path("relative")), "main")


@pytest.mark.parametrize("failure", ["launch", "wait", "invalid_outcome"])
def test_execution_boundary_failures_are_recorded_and_escalated(failure):
    async def scenario():
        h, access, _, _, _ = make()
        access.transient = False

        class BrokenAgent(Agent):
            async def wait(self):
                if failure == "wait":
                    raise RuntimeError("broken adapter")
                return Outcome("invalid")

        async def launch(*args):
            if failure == "launch":
                raise OSError("executable unavailable")
            return BrokenAgent()

        h.launch = launch
        await started(h)
        await settle(h)
        assert access.escalated == ["one"]
        assert len(access.failures) == 1

    asyncio.run(scenario())


@pytest.mark.parametrize("failure", ["launch", "timeout", "unknown"])
def test_merge_errors_release_serial_slot(failure):
    async def scenario():
        h, _, _, _, events = make(merge_timeout=0.01)
        h.complete = True
        agent = Agent(stopped=failure == "unknown")

        async def merge():
            if failure == "launch":
                raise OSError("merge unavailable")
            return agent

        h.merge = merge
        await h.merges()
        assert any(
            e == ("merge_finished" if failure == "unknown" else "merge_error") for e, _ in events
        )
        if failure != "launch":
            assert agent.killed

    asyncio.run(scenario())


def test_dispatch_provider_outage_is_logged_and_polled_again():
    async def scenario():
        h, access, _, _, events = make(poll_interval=0.001, epic="done")
        calls = 0

        async def complete(epic):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RuntimeError("temporary provider outage")
            return True

        async def merge():
            return Agent(Outcome("success"), stopped=True)

        access.epic_complete = complete
        h.merge = merge
        await asyncio.wait_for(h.run(), 0.5)
        assert calls == 2
        assert any(e == "dispatch_error" for e, _ in events)

    asyncio.run(scenario())


def test_shutdown_reaps_live_development_process_before_returning():
    async def scenario():
        h, _, launched, merged, _ = make(poll_interval=0.01)
        run = asyncio.create_task(h.run())
        while not launched:
            await asyncio.sleep(0)
        await asyncio.sleep(0)
        run.cancel()
        with pytest.raises(asyncio.CancelledError):
            await run
        assert launched[0][2].killed
        assert merged[0].killed

    asyncio.run(scenario())


@pytest.mark.parametrize("state", ["idle", "paused", "slow_provider"])
def test_monitor_heartbeats_continue_during_quiet_or_slow_work_and_stop_on_shutdown(state):
    async def scenario():
        h, access, _, merged, events = make(heartbeat_interval=0.01, poll_interval=1)
        access.items = []
        release = asyncio.Event()
        if state == "paused":
            h.pause()
        if state == "slow_provider":

            async def ready(*args, **kwargs):
                await release.wait()
                return []

            access.ready = ready
        run = asyncio.create_task(h.run())
        try:

            async def pulses():
                while sum(e == "heartbeat" for e, _ in events) < 3:
                    await asyncio.sleep(0.001)

            await asyncio.wait_for(pulses(), 0.5)
            assert merged and not merged[0].stopped.is_set()  # Slow merge too.
            heartbeats = [v for e, v in events if e == "heartbeat"]
            assert all(
                v["monitoring_status"] == ("paused" if state == "paused" else "idle")
                for v in heartbeats
            )
            assert all(v["interval_seconds"] == 0.01 for v in heartbeats)
        finally:
            run.cancel()
            with pytest.raises(asyncio.CancelledError):
                await run
        size = len(events)
        await asyncio.sleep(0.03)
        assert len(events) == size
        assert events[-1] == ("shutdown_completed", {"reason": "cancelled"})
        assert any(e == "shutdown_started" for e, _ in events)

    asyncio.run(scenario())


def test_active_heartbeat_and_timeout_identify_the_assignment():
    async def scenario():
        h, access, launched, _, events = make(timeout=0.04, heartbeat_interval=0.005)
        access.transient = False
        original = h.launch

        async def launch(item, interrupted):
            agent = await original(item, interrupted)
            agent.id = "development-123"
            return agent

        h.launch = launch
        run = asyncio.create_task(h.run())
        try:

            async def held():
                while not access.escalated:
                    await asyncio.sleep(0.001)

            await asyncio.wait_for(held(), 1)
            assert any(
                e == "heartbeat"
                and v["monitoring_status"] == "active"
                and v["active_items"] == [{"item": "one", "invocation": "development-123"}]
                for e, v in events
            )
            timeout = next(v for e, v in events if e == "development_timeout")
            assert timeout == {
                "item": "one",
                "role": "development",
                "invocation": "development-123",
                "timeout_seconds": 0.04,
                "outcome": "unknown",
            }
            assert launched[0][2].killed
        finally:
            run.cancel()
            await asyncio.gather(run, return_exceptions=True)

    asyncio.run(scenario())


def test_interruption_event_identifies_missing_result_attempt():
    async def scenario():
        h, _, launched, _, events = make()
        await started(h)
        launched[0][2].finish()
        await settle(h)
        event = next(v for e, v in events if e == "interrupted")
        assert event == {
            "item": "one",
            "role": "development",
            "invocation": None,
            "reason": "process_stopped_without_result",
        }

    asyncio.run(scenario())


def test_monitor_failure_emits_shutdown_and_stops_heartbeats():
    async def scenario():
        h, _, _, _, events = make(heartbeat_interval=0.005)

        async def broken():
            raise RuntimeError("monitor dependency failed")

        h.merges = broken
        with pytest.raises(RuntimeError, match="monitor dependency failed"):
            await h.run()
        assert events[-1] == ("shutdown_completed", {"reason": "error"})
        size = len(events)
        await asyncio.sleep(0.02)
        assert len(events) == size

    asyncio.run(scenario())


def test_event_loop_stall_does_not_emit_misleading_heartbeats():
    import time

    async def scenario():
        h, access, _, _, events = make(heartbeat_interval=0.005)
        access.items = []
        run = asyncio.create_task(h.run())
        await asyncio.sleep(0.02)
        try:
            before = sum(e == "heartbeat" for e, _ in events)
            assert before > 0
            time.sleep(0.04)  # noqa: ASYNC251 - deliberately stall the monitoring event loop.
            assert sum(e == "heartbeat" for e, _ in events) == before
            await asyncio.sleep(0.02)
            assert sum(e == "heartbeat" for e, _ in events) > before
        finally:
            run.cancel()
            await asyncio.gather(run, return_exceptions=True)

    asyncio.run(scenario())


class CountProvider:
    def __init__(self, value=0):
        self.value = value
        self.queries = []

    async def ready_count(self, **query):
        self.queries.append(query)
        return self.value


def test_count_gate_skips_empty_then_calls_selection_and_retains_judgment():
    async def run():
        provider = CountProvider()
        h, access, launched, _, events = make(work_item_provider=provider)
        await h.cycle()
        assert not access.queries and not launched
        provider.value = 20
        access.items = []  # Provider's stored Ready count is not a selection decision.
        await h.cycle()
        assert len(access.queries) == 1 and not launched
        access.items = [Item("one", "/one", "one")]
        await started(h)
        assert len(launched) == 1
        await h.cycle()  # Capacity is full; do not query again.
        assert len(provider.queries) == 3
        launched[0][2].finish(Outcome("success"))
        await settle(h)
        assert [fields["count"] for event, fields in events if event == "ready_count"] == [
            0,
            20,
            20,
        ]

    asyncio.run(run())


@pytest.mark.parametrize("value", [-1, True, 1.5, None, "1"])
def test_invalid_count_never_starts_access_agent(value):
    async def run():
        h, access, _, _, events = make(work_item_provider=CountProvider(value))
        await h.cycle()
        assert not access.queries
        assert events[-1][0] == "ready_count_failed"

    asyncio.run(run())


@pytest.mark.parametrize(
    "failure", [OSError("read"), RuntimeError("api"), ValueError("data"), None]
)
def test_count_failure_or_timeout_defers_selection(failure):
    class Provider:
        async def ready_count(self, **query):
            if failure:
                raise failure
            await asyncio.sleep(60)

    async def run():
        h, access, _, _, events = make(work_item_provider=Provider(), provider_timeout=0.01)
        await h.cycle()
        assert not access.queries
        assert events[-1][0] == "ready_count_failed"

    asyncio.run(run())


def test_count_scope_active_exclusions_and_pause_during_query():
    async def run():
        provider = CountProvider(1)
        h, access, launched, _, _ = make(work_item_provider=provider, epic="release", capacity=2)
        await started(h)
        assert provider.queries == [
            {"epic": "release", "outside": False, "excluded": []},
            {"epic": "release", "outside": True, "excluded": ["one"]},
        ]
        h.pause()
        await h.cycle()
        assert len(provider.queries) == 2
        h.resume()

        async def pause(**query):
            h.pause()
            return 1

        provider.ready_count = pause
        previous = len(access.queries)
        await h.cycle()
        assert len(access.queries) == previous
        launched[0][2].finish(Outcome("success"))
        await settle(h)

    asyncio.run(run())


@pytest.mark.parametrize("count", [0, 2, -1, True, "2", RuntimeError("offline")])
def test_blocked_check_counts_and_only_unblocks_positive_valid_results(count):
    from unittest.mock import AsyncMock

    async def scenario():
        h, access, _, _, events = make(epic="release")
        access.blocked_count = AsyncMock(return_value=count)
        if isinstance(count, Exception):
            access.blocked_count.side_effect = count
        access.unblock = AsyncMock(return_value={"status": "success", "detail": "checked"})
        h.pending = [(Item("retry", "/retry", "retry"), False)]
        await h.check_blocked()
        access.blocked_count.assert_awaited_once_with(epic="release", excluded=["retry"])
        assert access.unblock.await_count == (type(count) is int and count > 0)
        if access.unblock.await_count:
            access.unblock.assert_awaited_once_with(epic="release", excluded=["retry"])
            assert h.wake.is_set()
        assert any(
            name
            == ("blocked_count" if type(count) is int and count >= 0 else "blocked_count_failed")
            for name, _ in events
        )

    asyncio.run(scenario())


@pytest.mark.parametrize("failure", ["count", "inventory", "missing identities"])
def test_failed_discovery_still_processes_known_recovery_and_retries_promptly(tmp_path, failure):
    from unittest.mock import AsyncMock

    from backlog_harness.dispatch_receipts import DispatchReceipts

    async def scenario():
        provider = CountProvider(1)
        provider.blocked_count = AsyncMock(return_value=1)
        h, access, _, _, events = make(work_item_provider=provider, epic="release")
        h.recovery_store = DispatchReceipts(tmp_path)
        access.blocked_items = AsyncMock(return_value=[])
        if failure == "count":
            provider.blocked_count.side_effect = OSError("offline")
        elif failure == "inventory":
            access.blocked_items.side_effect = TimeoutError()
        h.recovery_store.save_write("pilot", "release", "rev", "update", {})
        h.recover_evidence = AsyncMock()
        assert await h.check_blocked() is False
        h.recover_evidence.assert_awaited_once_with(("unblock", "pilot", "rev"))
        assert await h.check_blocked() is False
        incident = "blocked_count_failed" if failure == "count" else "unblock_error"
        assert sum(name == incident for name, _ in events) == 1
        provider.blocked_count.side_effect = None
        provider.blocked_count.return_value = 0
        assert await h.check_blocked() is None
        assert incident not in h.outages

    asyncio.run(scenario())


def test_count_only_recovery_rechecks_without_relaunching_for_same_count():
    from unittest.mock import AsyncMock

    async def scenario():
        h, access, *_ = make()
        access.blocked_count = AsyncMock(side_effect=[3, 3, 2])
        access.unblock = AsyncMock(return_value={"status": "success", "detail": "assessed"})
        first = await h.check_blocked()
        assert first == 3
        assert await h.check_blocked(first) is None
        assert access.unblock.await_count == 1
        assert await h.check_blocked(first) == 2
        assert access.unblock.await_count == 2

    asyncio.run(scenario())


def test_blocked_check_pause_completion_and_pause_during_count():
    from unittest.mock import AsyncMock

    async def scenario():
        h, access, _, _, _ = make()
        access.blocked_count = AsyncMock(return_value=1)
        access.unblock = AsyncMock()
        h.pause()
        await h.check_blocked()
        h.resume()
        h.complete = True
        await h.check_blocked()
        access.blocked_count.assert_not_awaited()
        h.complete = False

        async def count(**kw):
            h.pause()
            return 1

        access.blocked_count.side_effect = count
        await h.check_blocked()
        access.unblock.assert_not_awaited()

    asyncio.run(scenario())


def test_blocked_provider_timeout_and_recovery_timeout_are_reported():
    from unittest.mock import AsyncMock

    async def scenario():
        h, access, _, _, events = make(provider_timeout=0.01, unblock_timeout=0.01)
        cancelled = []

        async def hang(**kw):
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.append(True)

        provider = type("Provider", (), {})()
        provider.blocked_count = AsyncMock(side_effect=hang)
        h.work_item_provider = provider
        access.unblock = AsyncMock(side_effect=hang)
        await h.check_blocked()
        assert events[-1][0] == "blocked_count_failed"
        access.unblock.assert_not_awaited()
        provider.blocked_count.side_effect = None
        provider.blocked_count.return_value = 1
        await h.check_blocked()
        assert events[-1][0] == "unblock_error"
        assert len(cancelled) == 2
        assert not h.scheduling_lock.locked()

    asyncio.run(scenario())


def test_periodic_blocked_checks_do_not_overlap_and_shutdown_cancels_recovery():
    from unittest.mock import AsyncMock

    async def scenario():
        h, access, _, _, _ = make(blocked_interval=0.01, heartbeat_interval=0.01)
        access.items = []
        entered, stopped = asyncio.Event(), asyncio.Event()
        access.blocked_count = AsyncMock(return_value=1)

        async def unblock(**kw):
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

        access.unblock = AsyncMock(side_effect=unblock)
        task = asyncio.create_task(h.run())
        await asyncio.wait_for(entered.wait(), 1)
        await asyncio.sleep(0.04)
        assert access.unblock.await_count == 1
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert stopped.is_set()

    asyncio.run(scenario())


def test_pause_while_blocked_recovery_waits_for_admission_lock():
    from unittest.mock import AsyncMock

    async def scenario():
        h, access, _, _, _ = make()
        counted = asyncio.Event()

        async def count(**kw):
            counted.set()
            return 1

        access.blocked_count = count
        access.unblock = AsyncMock()
        async with h.scheduling_lock:
            task = asyncio.create_task(h.check_blocked())
            await counted.wait()
            await asyncio.sleep(0)
            h.pause()
        await task
        access.unblock.assert_not_awaited()

    asyncio.run(scenario())


def test_blocked_monitor_failure_is_supervised():
    async def scenario():
        h, _, _, _, events = make(heartbeat_interval=0.005)

        async def broken():
            raise RuntimeError("blocked monitor failed")

        h.blocked_checks = broken
        with pytest.raises(RuntimeError, match="blocked monitor failed"):
            await h.run()
        assert events[-1] == ("shutdown_completed", {"reason": "error"})

    asyncio.run(scenario())


@pytest.mark.parametrize("setting", ["blocked_interval", "unblock_timeout"])
@pytest.mark.parametrize("value", [0, -1, True, float("nan"), float("inf")])
def test_invalid_blocked_timing(setting, value):
    with pytest.raises(ValueError):
        make(**{setting: value})


def test_interrupted_retry_exhaustion_records_automatic_cause():
    async def scenario():
        h, access, launched, _, events = make()
        for _ in range(3):
            await started(h)
            launched[-1][2].finish()
            await settle(h)
        assert not access.failures
        assert len(launched) == 3 and not h.pending
        reason = "Retry limit exhausted after 2 retries: process stopped without delivery outcome"
        assert access.failure_reasons == [reason]
        assert (
            "failure_escalation",
            {
                "item": "one",
                "reason": reason,
                "status": "user_action_required",
                "detail": "Which target should be used?",
            },
        ) in events

    asyncio.run(scenario())


def test_evidence_dispatch_idle_day_restart_and_single_target(tmp_path):
    from unittest.mock import AsyncMock

    from backlog_harness.dispatch_receipts import DispatchReceipts

    async def scenario():
        observer = AsyncMock()
        observer.dispatch_events.return_value = []
        receipts = DispatchReceipts(tmp_path)
        h, access, launched, merged, _ = make(work_item_provider=observer, receipts=receipts)
        access.ready = AsyncMock(return_value=[])
        # One day at the deployed two-minute polling interval.
        for _ in range(720):
            await h.cycle()
        assert not launched and not merged
        access.ready.assert_not_awaited()
        observer.dispatch_events.return_value = [["ready", "first-child", "accepted-v1"]]
        await h.cycle()
        await asyncio.gather(*h.preparing.values())
        access.ready.assert_awaited_once()
        assert access.ready.await_args.kwargs["target"] == "first-child"
        # An already excluded Ready version is still offered after restart.
        # Recovery receives it once and development is not launched again.
        h.receipts = DispatchReceipts(tmp_path)
        access.unblock = AsyncMock(return_value={"status": "success"})
        await h.cycle()
        await h.recovery_job
        assert access.unblock.await_args.kwargs["target"] == "first-child"
        assert "accepted-v1" in access.unblock.await_args.kwargs["evidence"]
        await h.cycle()
        access.ready.assert_awaited_once()
        access.unblock.assert_awaited_once()
        observer.dispatch_events.return_value = [["unblock", "pilot", "bridge-v2"]]
        await h.cycle()
        await h.recovery_job
        assert access.unblock.await_count == 2
        agent = Agent(Outcome("success"), stopped=True)
        h.merge = AsyncMock(return_value=agent)
        receipts.enqueue(("merge", "candidate", "approved-v2"))
        await h.cycle()
        h.receipts = DispatchReceipts(tmp_path)
        await h.cycle()
        await h.merge_job
        h.merge.assert_awaited_once_with(target="candidate", evidence="approved-v2")

    asyncio.run(scenario())


@pytest.mark.parametrize("first", ["success", "timeout", "failed"])
def test_reassess_only_current_blocker_after_interval_and_restart(tmp_path, monkeypatch, first):
    from unittest.mock import AsyncMock

    from backlog_harness import dispatch_receipts

    async def scenario():
        now = 1000
        monkeypatch.setattr(dispatch_receipts.time, "time", lambda: now)
        observer = AsyncMock()
        event = ["unblock", "pilot", "same blocker"]
        observer.dispatch_events.return_value = [event]
        h, access, *_ = make(
            work_item_provider=observer,
            receipts=dispatch_receipts.DispatchReceipts(tmp_path),
            blocked_interval=60,
        )
        access.unblock = AsyncMock(
            side_effect=[
                TimeoutError() if first == "timeout" else {"status": first},
                {"status": "user_action_required", "detail": "Choose a supported target"},
            ]
        )
        await h.cycle()
        await h.recovery_job
        h.receipts = dispatch_receipts.DispatchReceipts(tmp_path)
        h.receipts.recover()
        await h.cycle()
        assert access.unblock.await_count == 1
        now += 60
        observer.dispatch_events.return_value = []
        await h.cycle()
        assert access.unblock.await_count == 1
        observer.dispatch_events.return_value = [event]
        await h.cycle()
        await h.recovery_job
        assert access.unblock.await_count == 2

    asyncio.run(scenario())


def test_blockers_take_turns_while_developer_capacity_is_full(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock

    from backlog_harness.dispatch_receipts import DispatchReceipts

    async def scenario():
        observer = AsyncMock()
        events = [["unblock", name, "version"] for name in ("first", "second")]
        observer.dispatch_events.return_value = events
        h, access, launched, *_ = make(
            work_item_provider=observer, receipts=DispatchReceipts(tmp_path)
        )
        h.dispatch(Item("busy", "/busy", "busy"), False)
        access.unblock = AsyncMock(return_value={"status": "success", "detail": "Still blocked"})
        now = 1000
        monkeypatch.setattr("backlog_harness.dispatch_receipts.time.time", lambda: now)
        for _ in range(2):
            await h.cycle()
            await h.recovery_job
        await h.cycle()
        assert access.unblock.await_count == 2
        now += h.blocked_interval
        await h.cycle()
        await h.recovery_job
        calls = access.unblock.await_args_list
        assert [call.kwargs["target"] for call in calls] == ["first", "second", "first"]
        assert calls[-1].kwargs["previous_assessment"] == "Still blocked"
        observer.dispatch_events.return_value = []
        await h.cycle()
        assert access.unblock.await_count == 3
        launched[0][2].id = "busy-worker"
        launched[0][2].finish(Outcome("success"))
        await settle(h)

    asyncio.run(scenario())


def test_legacy_blocker_attempts_become_eligible_only_on_observation(tmp_path):
    import sqlite3
    from contextlib import closing

    from backlog_harness.dispatch_receipts import DispatchReceipts

    with closing(sqlite3.connect(tmp_path / "dispatch-receipts.sqlite3")) as db, db:
        db.execute(
            "CREATE TABLE receipts(action,item,evidence,state,detail,"
            "PRIMARY KEY(action,item,evidence))"
        )
        db.executemany(
            "INSERT INTO receipts VALUES (?,?,?,?,NULL)",
            [
                ("unblock", "old", "same", "finished"),
                ("unblock", "lost", "same", "started"),
                ("ready", "delivered", "same", "finished"),
            ],
        )
    records = DispatchReceipts(tmp_path)
    records.recover()
    assert records.pending_handoffs() == []
    assert records.start(("unblock", "old", "same"))
    assert records.start(("unblock", "lost", "same"))
    assert not records.start(("ready", "delivered", "same"))


@pytest.mark.parametrize("state", ["completed", "accepted"])
def test_restart_closes_stale_handoff_without_an_agent(tmp_path, state):
    from unittest.mock import AsyncMock

    from backlog_harness.dispatch_receipts import DispatchReceipts

    async def scenario():
        observer = AsyncMock()
        observer.item_status.return_value = state
        observer.dispatch_events.return_value = []
        receipts = DispatchReceipts(tmp_path)
        receipts.start(("ready", "old-item", "v1"))
        receipts.recover()
        (event,) = receipts.pending_handoffs()
        h, access, *_ = make(work_item_provider=observer, receipts=receipts)
        access.reconcile = AsyncMock()
        await h.cycle()
        await h.recovery_job
        access.reconcile.assert_not_awaited()
        assert receipts.finished(event) == f"Already {state}"

    asyncio.run(scenario())


def test_interrupted_ready_reconciles_before_routing_same_version_to_recovery(
    tmp_path, monkeypatch
):
    from backlog_harness.dispatch_receipts import DispatchReceipts

    now = 1000
    monkeypatch.setattr("backlog_harness.dispatch_receipts.time.time", lambda: now)
    records = DispatchReceipts(tmp_path)
    ready = ("ready", "item", "v1")
    assert records.start(ready)
    records.recover()
    (reconcile,) = records.pending_handoffs()
    assert records.start(reconcile)
    records.finish(reconcile, "tracker offline", recheck_in=60)
    assert not records.pending_handoffs()
    assert records.route_declined([ready]) == [ready]
    now += 60
    assert records.pending_handoffs() == [reconcile]
    assert records.start(reconcile)
    records.finish_reconciliation(reconcile, "No assignment exists")
    assert not records.pending_handoffs()
    (recovered,) = records.route_declined([ready])
    assert recovered[:2] == ("unblock", "item")
    assert "No assignment exists" in recovered[2]
    newer = ("ready", "item", "v2")
    assert records.route_declined([newer]) == [newer]


def test_reaped_assignment_resumes_once_for_same_ready_revision(tmp_path):
    from backlog_harness.dispatch_receipts import DispatchReceipts

    receipts = DispatchReceipts(tmp_path)
    item = Item("audit", str(tmp_path / "audit in progress"), "codex/audit")
    event = ("ready", item.id, "eligible-v1")
    assert receipts.start(event)
    receipts.assigned(event, item)
    assert receipts.resume_stopped(event) is None
    receipts.stopped(item.id)
    restarted = DispatchReceipts(tmp_path)
    restarted.recover()
    assert not restarted.pending_handoffs()
    assert restarted.resume_stopped(("ready", item.id, "changed")) is None
    assert restarted.resume_stopped(event) == f"{item.branch} {item.worktree}"
    assert restarted.resume_stopped(event) is None


def test_only_discriminated_preparation_refusal_can_register_a_resume(tmp_path):
    from backlog_harness.dispatch_receipts import DispatchReceipts

    store = DispatchReceipts(tmp_path)
    legacy = ("ready", "legacy", "v1")
    refused = ("ready", "pilot", "v1")
    interrupted = ("ready", "interrupted", "v1")
    for event in (legacy, refused, interrupted):
        assert store.start(event)
    store.exclude(legacy, "Old controller returned no assignment")
    store.preparation_refused(refused, "Access refused the registered assignment")
    store.check_stopped_assignment(interrupted[1], interrupted[2], "Interrupted preparation")
    record = {
        "binding": {"id": "pilot", "worktree": str(tmp_path), "branch": "work/pilot"},
        "payload": {
            "primary_locator": "backlog/ready/pilot.md",
            "ready_revision": "v1",
            "checkpoint_path": "backlog/running/pilot.md",
            "checkpoint_tip": "a" * 40,
            "preserve_dirty_work": True,
            "preserve_outstanding_gates": True,
        },
    }

    assert not store.register_resume(legacy, record)
    assert store.register_resume(refused, record)
    assert not store.register_resume(interrupted, record)
    assert store.registered_resume(refused) == record
    assert store.start(refused)
    store.assigned(refused, Item(**record["binding"]))
    store.stopped("pilot")
    assert DispatchReceipts(tmp_path).registered_resume(refused) == record
    store.reject_registered_resume(refused, "Git binding no longer verifies")
    assert store.registered_resume(refused) == record
    assert not store.registered_resume_due(refused)
    assert store.registered_resume(("ready", "pilot", "changed")) is None
    assert store.registered_resume(refused) is None


@pytest.mark.parametrize("outage", [False, True])
@pytest.mark.parametrize("held", [False, True])
def test_registered_assignment_bypasses_refusing_access_and_launches_once(tmp_path, outage, held):
    from unittest.mock import AsyncMock

    from backlog_harness.dispatch_receipts import DispatchReceipts
    from backlog_harness.work_item_provider import FileWorkItemProvider

    async def scenario():
        state = tmp_path / "state"
        state.mkdir()
        store = DispatchReceipts(state)
        event = ("ready", "pilot", "ready-v1")
        assert store.start(event)
        store.preparation_refused(event, "The access model refused this preserved workspace")
        if held:
            store.watch_reconciliation(
                "pilot",
                {
                    "fingerprint": "unchanged-dirty-assignment",
                    "evidence": "checkpoint",
                    "generation": "old-controller",
                    "attempts": 2,
                    "hold": True,
                    "outcome": {"status": "success", "detail": "Preserve unpublished work."},
                },
            )
        worktree = tmp_path / "worktree"
        worktree.mkdir()
        dirty = worktree / "dirty.bin"
        original = b"uncommitted\x00work\xff"
        dirty.write_bytes(original)
        record = {
            "binding": {"id": "pilot", "worktree": str(worktree), "branch": "work/pilot"},
            "payload": {
                "primary_locator": "backlog/ready/pilot.md",
                "ready_revision": "ready-v1",
                "checkpoint_path": "backlog/running/pilot.md",
                "checkpoint_tip": "a" * 40,
                "preserve_dirty_work": True,
                "preserve_outstanding_gates": True,
            },
        }
        tracker = FileWorkItemProvider(
            str(tmp_path),
            ["backlog/ready"],
            "status-folders",
            ["observe"],
            recovery_command=["recover"],
        )
        tracker.dispatch_events = AsyncMock(return_value=[event])
        tracker.registered_assignment = AsyncMock(return_value=record)
        tracker.item_status = AsyncMock(return_value="blocked")
        h, access, launched, *_ = make(receipts=store, work_item_provider=tracker)
        access.ready = AsyncMock(side_effect=AssertionError("Access preparation must be bypassed"))

        if outage:
            assert store.register_resume(event, record)
            tracker.registered_assignment.side_effect = TimeoutError()
            await checked_cycle(h)
            assert not launched and store.registered_resume_due(event)
            assert not store.pending_writes()
            h.registered_retry_at.clear()
            tracker.registered_assignment.side_effect = None
        await checked_cycle(h)
        await asyncio.sleep(0)
        await checked_cycle(h)

        assert len(launched) == 1
        assert launched[0][0] == Item(**record["binding"])
        assert launched[0][1] == RegisteredResume(**record["payload"])
        assert dirty.read_bytes() == original
        if held:
            assert tracker.dispatch_events.await_args.kwargs["watches"]["pilot"]["hold"]
            assert store.reconciliation_watches()["pilot"]["attempts"] == 2
        assert store.pending_writes() == []
        launched[0][2].finish(Outcome("blocked"))
        await settle(h)
        assert store.registered_resume(event) is None

    asyncio.run(scenario())


def test_registered_resume_survives_crash_before_worker_reservation(tmp_path):
    from unittest.mock import AsyncMock

    from backlog_harness.dispatch_receipts import DispatchReceipts
    from backlog_harness.work_item_provider import FileWorkItemProvider

    async def scenario():
        state = tmp_path / "state"
        state.mkdir()
        store = DispatchReceipts(state)
        event = ("ready", "pilot", "ready-v1")
        assert store.start(event)
        store.preparation_refused(event, "No assignment returned")
        worktree = tmp_path / "worktree"
        worktree.mkdir()
        record = {
            "binding": {"id": "pilot", "worktree": str(worktree), "branch": "work/pilot"},
            "payload": {
                "primary_locator": "backlog/ready/pilot.md",
                "ready_revision": "ready-v1",
                "checkpoint_path": "backlog/running/pilot.md",
                "checkpoint_tip": "a" * 40,
                "preserve_dirty_work": True,
                "preserve_outstanding_gates": True,
            },
        }
        tracker = FileWorkItemProvider(
            str(tmp_path),
            ["backlog/ready"],
            "status-folders",
            ["observe"],
            recovery_command=["recover"],
        )
        tracker.dispatch_events = AsyncMock(return_value=[event])
        tracker.registered_assignment = AsyncMock(return_value=record)
        first, first_access, first_launches, *_ = make(receipts=store, work_item_provider=tracker)
        first_access.ready = AsyncMock(side_effect=AssertionError("must not prepare again"))
        first.dispatch = lambda *_args, **_kwargs: None
        await checked_cycle(first)
        assert not first_launches and store.registered_resume(event) == record

        restarted = DispatchReceipts(state)
        restarted.recover()
        second, second_access, launched, *_ = make(receipts=restarted, work_item_provider=tracker)
        second_access.ready = AsyncMock(side_effect=AssertionError("must not prepare again"))
        await checked_cycle(second)
        await asyncio.sleep(0)

        assert len(launched) == 1
        assert isinstance(launched[0][1], RegisteredResume)
        launched[0][2].finish(Outcome("blocked"))
        tracker.item_status = AsyncMock(return_value="blocked")
        await settle(second)
        assert restarted.pending_writes() == []

    asyncio.run(scenario())


def test_pidless_reserved_worker_restarts_as_registered_resume_not_interruption(tmp_path):
    from unittest.mock import AsyncMock

    from backlog_harness.dispatch_receipts import DispatchReceipts
    from backlog_harness.work_item_provider import FileWorkItemProvider
    from backlog_harness.worker_owner import WorkerOwners

    async def scenario():
        state = tmp_path / "state"
        state.mkdir()
        store = DispatchReceipts(state)
        event = ("ready", "pilot", "ready-v1")
        item = Item("pilot", str(tmp_path / "worktree"), "work/pilot")
        Path(item.worktree).mkdir()
        record = {
            "binding": item.__dict__,
            "payload": {
                "primary_locator": "backlog/ready/pilot.md",
                "ready_revision": "ready-v1",
                "checkpoint_path": "backlog/running/pilot.md",
                "checkpoint_tip": "a" * 40,
                "preserve_dirty_work": True,
                "preserve_outstanding_gates": True,
            },
        }
        assert store.start(event)
        store.preparation_refused(event, "No assignment returned")
        assert store.register_resume(event, record)
        assert store.activate_registered_resume(event, item)
        owners = WorkerOwners(state)
        owners.reserve("crashed-before-pid", item.__dict__)
        tracker = FileWorkItemProvider(
            str(tmp_path),
            ["backlog/ready"],
            "status-folders",
            ["observe"],
            recovery_command=["recover"],
        )
        tracker.dispatch_events = AsyncMock(return_value=[event])
        tracker.registered_assignment = AsyncMock(return_value=record)
        tracker.item_status = AsyncMock(return_value="blocked")
        h, access, launched, *_ = make(
            receipts=store,
            work_item_provider=tracker,
            poll_interval=0.01,
            heartbeat_interval=0.01,
        )
        access.ready = AsyncMock(side_effect=AssertionError("must not prepare again"))
        access.restore_workers = owners.restore
        access.release_worker = lambda invocation: owners.forget(invocation)
        access.worker_ownership = lambda **query: owners.ownership(**query)
        running = asyncio.create_task(h.run())
        for _ in range(100):
            if launched:
                break
            await asyncio.sleep(0.01)
        assert len(launched) == 1
        assert isinstance(launched[0][1], RegisteredResume)
        assert launched[0][1] is not True
        launched[0][2].finish(Outcome("blocked"))
        for _ in range(100):
            if not h.active:
                break
            await asyncio.sleep(0.01)
        h.complete = True
        h.wake.set()
        await asyncio.wait_for(running, 2)
        assert len(launched) == 1 and store.pending_writes() == []

    asyncio.run(scenario())


@pytest.mark.parametrize("receipt", ["legacy", "reconciling"])
def test_ambiguous_or_reconciling_refusal_never_adopts_registered_assignment(tmp_path, receipt):
    from unittest.mock import AsyncMock

    from backlog_harness.dispatch_receipts import DispatchReceipts
    from backlog_harness.work_item_provider import FileWorkItemProvider

    async def scenario():
        state = tmp_path / "state"
        state.mkdir()
        store = DispatchReceipts(state)
        event = ("ready", "pilot", "ready-v1")
        assert store.start(event)
        if receipt == "legacy":
            store.exclude(event, "Old ambiguous exclusion")
        else:
            store.preparation_refused(event, "No assignment returned")
            store.enqueue(("reconcile", "pilot", "Check the existing assignment"))
        tracker = FileWorkItemProvider(
            str(tmp_path),
            ["backlog/ready"],
            "status-folders",
            ["observe"],
            recovery_command=["recover"],
        )
        tracker.dispatch_events = AsyncMock(return_value=[event])
        tracker.registered_assignment = AsyncMock()
        tracker.item_status = AsyncMock(return_value="ready")
        h, access, launched, *_ = make(receipts=store, work_item_provider=tracker)
        access.unblock = AsyncMock(return_value={"status": "success", "detail": "Checked"})
        access.reconcile = AsyncMock(return_value={"status": "success", "detail": "Checked"})

        await h.cycle()
        if h.recovery_job:
            await h.recovery_job

        tracker.registered_assignment.assert_not_awaited()
        assert not launched

    asyncio.run(scenario())


def test_live_worker_owner_blocks_registered_provider_read(tmp_path):
    from unittest.mock import AsyncMock

    from backlog_harness.dispatch_receipts import DispatchReceipts
    from backlog_harness.work_item_provider import FileWorkItemProvider

    async def scenario():
        state = tmp_path / "state"
        state.mkdir()
        store = DispatchReceipts(state)
        event = ("ready", "pilot", "ready-v1")
        assert store.start(event)
        store.preparation_refused(event, "No assignment returned")
        tracker = FileWorkItemProvider(
            str(tmp_path),
            ["backlog/ready"],
            "status-folders",
            ["observe"],
            recovery_command=["recover"],
        )
        tracker.dispatch_events = AsyncMock(return_value=[event])
        tracker.registered_assignment = AsyncMock()
        h, access, launched, *_ = make(receipts=store, work_item_provider=tracker)
        access.worker_ownership = lambda **_query: (
            "live",
            "pilot",
            str(tmp_path / "worktree"),
            "work/pilot",
            123,
        )

        await h.cycle()

        tracker.registered_assignment.assert_not_awaited()
        assert not launched and store.pending_writes() == []

    asyncio.run(scenario())


def test_new_ready_revision_ignores_old_registered_resume_and_prepares_fresh(tmp_path):
    from unittest.mock import AsyncMock

    from backlog_harness.dispatch_receipts import DispatchReceipts
    from backlog_harness.work_item_provider import FileWorkItemProvider

    async def scenario():
        state = tmp_path / "state"
        state.mkdir()
        store = DispatchReceipts(state)
        old = ("ready", "pilot", "old")
        assert store.start(old)
        store.preparation_refused(old, "No assignment returned")
        old_record = {
            "binding": {"id": "pilot", "worktree": str(tmp_path), "branch": "work/old"},
            "payload": {
                "primary_locator": "backlog/ready/pilot.md",
                "ready_revision": "old",
                "checkpoint_path": "backlog/running/pilot.md",
                "checkpoint_tip": "a" * 40,
                "preserve_dirty_work": True,
                "preserve_outstanding_gates": True,
            },
        }
        assert store.register_resume(old, old_record)
        new = ("ready", "pilot", "new")
        fresh = Item("pilot", str(tmp_path), "work/new")
        tracker = FileWorkItemProvider(
            str(tmp_path),
            ["backlog/ready"],
            "status-folders",
            ["observe"],
            recovery_command=["recover"],
        )
        tracker.dispatch_events = AsyncMock(return_value=[new])
        tracker.registered_assignment = AsyncMock()
        h, access, launched, *_ = make(receipts=store, work_item_provider=tracker)
        access.ready = AsyncMock(return_value=[fresh])

        await h.cycle()
        await asyncio.gather(*h.preparing.values())
        await asyncio.sleep(0)

        tracker.registered_assignment.assert_not_awaited()
        access.ready.assert_awaited_once()
        assert len(launched) == 1
        assert launched[0][0] == fresh
        assert not isinstance(launched[0][1], RegisteredResume)
        assert launched[0][1] is False
        assert store.finished(old) == "superseded"
        assert store.assigned_revision(fresh, fresh.worktree) == new[2]
        assert h.assigned_revisions == {fresh.id: new[2]}
        assert store.registered_resume(old) is None
        launched[0][2].finish(Outcome("blocked"))
        tracker.item_status = AsyncMock(return_value="blocked")
        await settle(h)

    asyncio.run(scenario())


@pytest.mark.parametrize("action", ["reconcile", "unblock"])
def test_stalled_recovery_allows_unrelated_development(tmp_path, action):
    from unittest.mock import AsyncMock

    from backlog_harness.dispatch_receipts import DispatchReceipts

    async def scenario():
        observer = AsyncMock()
        observer.dispatch_events.return_value = [
            [action, "blocked", "checkpoint"],
            ["ready", "blocked", "same item"],
            ["ready", "one", "approved"],
        ]
        h, access, launched, _, _ = make(
            work_item_provider=observer, receipts=DispatchReceipts(tmp_path)
        )
        release = asyncio.Event()

        async def stalled(*args, **kwargs):
            await release.wait()
            return {"status": "success"}

        setattr(access, action, stalled)
        access.ready = AsyncMock(return_value=access.items)
        await asyncio.wait_for(h.cycle(), 1)
        await asyncio.wait_for(h.cycle(), 1)
        await asyncio.sleep(0)
        await asyncio.gather(*h.preparing.values())
        await asyncio.sleep(0)
        assert [item.id for item, _, _ in launched] == ["one"]
        assert not h.recovery_job.done()
        launched[0][2].id = "test-worker"
        release.set()
        await h.recovery_job
        launched[0][2].finish(Outcome("blocked"))
        await settle(h)

    asyncio.run(scenario())


@pytest.mark.parametrize("reported", ["blocked", "waiting", "user_action_required"])
@pytest.mark.parametrize("matches", [True, False])
def test_saved_outcome_settles_without_recovery(tmp_path, reported, matches):
    from unittest.mock import AsyncMock

    from backlog_harness.dispatch_receipts import DispatchReceipts

    async def scenario():
        observer = AsyncMock()
        observer.item_status.return_value = reported if matches else "running"
        receipts = DispatchReceipts(tmp_path)
        h, access, launched, _, _ = make(work_item_provider=observer, receipts=receipts)
        h.dispatch(access.items[0])
        await asyncio.sleep(0)
        agent = launched[0][2]
        agent.id = "worker"
        agent.finish(Outcome(reported))
        await settle(h)
        observer.item_status.assert_awaited_once_with("one")
        assert receipts.pending_handoffs() == ([] if matches else [("reconcile", "one", "worker")])

    asyncio.run(scenario())


def test_parallel_admission_starts_independent_items_within_capacity(tmp_path):
    from unittest.mock import AsyncMock

    from backlog_harness.dispatch_receipts import DispatchReceipts

    async def scenario():
        observer = AsyncMock()
        observer.dispatch_events.return_value = [
            ["ready", name, "v1"] for name in ("slow", "fast", "third")
        ]
        h, access, launched, _, _ = make(
            capacity=2, work_item_provider=observer, receipts=DispatchReceipts(tmp_path)
        )
        release = asyncio.Event()

        async def ready(*args, target, **kwargs):
            if target == "slow":
                await release.wait()
            return [Item(target, str(tmp_path / target), target)]

        access.ready = ready
        await h.cycle()
        await asyncio.wait_for(h.preparing["fast"], 1)
        await h.cycle()
        assert set(h.active) == {"fast"}
        assert set(h.preparing) == {"slow"}
        release.set()
        await h.preparing["slow"]
        await asyncio.sleep(0)
        assert {item.id for item, _, _ in launched} == {"fast", "slow"}
        for _, _, agent in launched:
            agent.id = "fixture"
            agent.finish(Outcome("blocked"))
        await settle(h)

    asyncio.run(scenario())


@pytest.mark.parametrize("decline", ["exclude", "preparation_refused"])
def test_status_only_ready_can_retry_its_exact_declined_revision(tmp_path, decline):
    from backlog_harness.dispatch_receipts import DispatchReceipts

    receipts = DispatchReceipts(tmp_path)
    ready = ("ready", "item", "old")
    receipts.start(ready)
    getattr(receipts, decline)(ready, "Workspace unavailable")
    (check,) = receipts.route_declined([ready])
    assert receipts.start(check)
    receipts.finish(check, "Other revision confirmed", retry_ready_revision="other")
    assert receipts.route_declined([ready])[0][0] == "unblock"
    assert receipts.start(check)
    receipts.finish(check, "Original revision confirmed", retry_ready_revision="old")
    assert receipts.route_declined([ready]) == [ready]
    assert receipts.start(ready)


def test_recovery_allowance_and_error_reporting_survive_restart(tmp_path):
    from backlog_harness.dispatch_receipts import DispatchReceipts

    first = DispatchReceipts(tmp_path)
    assert first.report_recovery_error("one")
    assert not first.report_recovery_error("one")
    assert not first.decision_due("one")
    second = DispatchReceipts(tmp_path)
    assert not second.decision_due("one")
    assert second.decision_due("one")
    assert not second.decision_due("other")
    assert second.decision_due("one")
    second.end_recovery("one")
    assert not second.decision_due("one")
    assert second.report_recovery_error("one")


def test_legacy_confirmation_is_due_only_for_an_observed_blocker(tmp_path):
    from backlog_harness.dispatch_receipts import DispatchReceipts

    db = DispatchReceipts(tmp_path)
    event = ("unblock", "one", "cause")
    assert db.start(event)
    db.finish(event, "Confirmed existing Blocked status.", recheck_in=900)
    assert not db.start(event)
    db.recover()
    assert not db.pending_handoffs()
    assert db.start(event)


def test_tracker_outage_reports_once_across_restart_and_again_after_recovery(tmp_path):
    from backlog_harness.dispatch_receipts import DispatchReceipts

    controller, _, _, _, first = make(receipts=DispatchReceipts(tmp_path))
    controller.tracker_health("blocked_count_failed", "offline")
    controller.tracker_health("blocked_count_failed", "still offline")
    assert len(first) == 1

    restarted, _, _, _, second = make(receipts=DispatchReceipts(tmp_path))
    restarted.tracker_health("blocked_count_failed", "still offline")
    assert second == []
    restarted.tracker_health("blocked_count_failed")
    restarted.tracker_health("blocked_count_failed", "new outage")
    assert second == [("blocked_count_failed", {"level": "ERROR", "detail": "new outage"})]


def test_shutdown_ends_polling_when_a_provider_returns_during_cancellation():
    async def scenario():
        from unittest.mock import AsyncMock

        harness, _, _, _, events = make(heartbeat_interval=0.01)
        entered = asyncio.Event()

        async def read():
            entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                return  # A response and shutdown can arrive together.

        harness.cycle = AsyncMock(side_effect=read)
        runner = asyncio.create_task(harness.run())
        await entered.wait()
        runner.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(runner, 2)
        assert harness.cycle.await_count == 1
        assert events[-1][0] == "shutdown_completed"

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("stored", "reported", "closed"),
    [
        ("waiting", "waiting", True),
        ("user_action_required", "user_action_required", True),
        ("blocked", "waiting", False),
        ("running", "user_action_required", False),
        (TimeoutError(), "user_action_required", False),
    ],
)
@pytest.mark.parametrize("native", [True, False])
def test_count_scheduler_ends_only_confirmed_recovery_episodes(
    tmp_path, stored, reported, closed, native
):
    from unittest.mock import AsyncMock, Mock

    from backlog_harness.dispatch_receipts import DispatchReceipts

    async def scenario():
        h, access, launched, _, events = make()
        store = h.recovery_store = DispatchReceipts(tmp_path)
        for _ in range(2):
            assert not store.decision_due("one")
        lookup = AsyncMock()
        if native:
            h.work_item_provider = Mock(item_status=lookup)
            lookup.return_value = stored
        else:
            access.read_recovery = lookup
            if isinstance(stored, str):
                lookup.return_value = {"state": stored.replace("_", " ").title()}
        if isinstance(stored, Exception):
            lookup.side_effect = stored
        h.dispatch(access.items[0])
        await asyncio.sleep(0)
        launched[0][2].finish(Outcome(reported))
        await settle(h)
        lookup.assert_awaited_once_with("one")
        assert store.decision_due("one") is not closed
        if stored == "blocked":
            assert h.blocked_reported.is_set()
        if isinstance(stored, Exception):
            assert any(event == "status_read_failed" for event, _ in events)

    asyncio.run(scenario())


@pytest.mark.parametrize("state", ["user_action_required", "superseded"])
def test_escalation_resets_the_allowance_only_for_a_confirmed_question(tmp_path, state):
    from unittest.mock import AsyncMock

    from backlog_harness.dispatch_receipts import DispatchReceipts

    h, access, *_ = make()
    store = h.recovery_store = DispatchReceipts(tmp_path)
    for _ in range(2):
        store.decision_due("one")
    access.escalate = AsyncMock(return_value={"status": state, "detail": "Observed decision."})
    asyncio.run(h.escalate(access.items[0], "Cannot continue this repair."))
    (event,) = store.pending_writes()
    assert store.start(event)
    asyncio.run(h.recover_evidence(event))
    assert not store.pending_writes()
    assert store.has_recovery("one") == (state == "superseded")


def test_count_scheduler_skips_agent_status_reads_without_a_recovery_attempt(tmp_path):
    from unittest.mock import AsyncMock

    from backlog_harness.dispatch_receipts import DispatchReceipts

    async def scenario():
        h, access, launched, *_ = make()
        h.recovery_store = DispatchReceipts(tmp_path)
        access.read_recovery = AsyncMock()
        h.dispatch(access.items[0])
        await asyncio.sleep(0)
        launched[0][2].finish(Outcome("waiting"))
        await settle(h)
        access.read_recovery.assert_not_called()

    asyncio.run(scenario())


def test_interrupted_epic_check_resumes_and_survives_a_temporary_tracker_outage(tmp_path):
    from unittest.mock import AsyncMock

    from backlog_harness.dispatch_receipts import DispatchReceipts

    async def scenario():
        event = ("epic_check", "release", "all blockers resolved")
        previous = DispatchReceipts(tmp_path)
        assert previous.start(event)
        receipts = DispatchReceipts(tmp_path)
        receipts.recover()
        tracker = AsyncMock()
        tracker.dispatch_events.return_value = [event]
        h, access, _, _, events = make(
            epic="release", work_item_provider=tracker, receipts=receipts, poll_interval=0.01
        )
        access.epic_complete = AsyncMock(side_effect=[OSError("offline"), TimeoutError(), True])
        await h.evidence_cycle()
        await h.evidence_cycle()
        assert not h.complete and access.epic_complete.await_count == 1
        await asyncio.sleep(0.02)
        await h.evidence_cycle()
        assert not h.complete
        await asyncio.sleep(0.02)
        await h.evidence_cycle()
        assert h.complete and receipts.finished(event) == "complete"
        assert sum(name == "epic_check_failed" for name, _ in events) == 1
        assert not receipts.open_outages()

    asyncio.run(scenario())


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize(
    "failure", [RuntimeError("read failed"), {"status": "failed", "detail": "No plan"}]
)
def test_named_blocker_retries_at_its_deadline_without_waiting_for_inventory(
    tmp_path, restart, failure
):
    from unittest.mock import AsyncMock

    from backlog_harness.dispatch_receipts import DispatchReceipts

    async def scenario():
        event = ("unblock", "pilot", "rev")
        store = DispatchReceipts(tmp_path)
        if restart:
            assert store.start(event)
            store.finish(event, "Prior failure", recheck_in=0.08)
            store = DispatchReceipts(tmp_path)
            store.recover()
        h, access, *_ = make(poll_interval=0.08, blocked_interval=60)
        h.recovery_store = store
        access.blocked_items = AsyncMock(return_value=[{"id": "pilot", "revision": "rev"}])
        finished = asyncio.Event()

        async def recover(**fields):
            if not restart and access.unblock.await_count == 1:
                if isinstance(failure, Exception):
                    raise failure
                return failure
            access.blocked_items.return_value = []
            finished.set()
            return {"status": "success", "recovery_state": "Waiting", "detail": "Queued"}

        access.unblock = AsyncMock(side_effect=recover)
        monitor = asyncio.create_task(h.blocked_checks())
        try:
            await asyncio.wait_for(finished.wait(), 2)
            assert access.blocked_items.await_count == 2
            assert access.unblock.await_count == (1 if restart else 2)
        finally:
            monitor.cancel()
            with pytest.raises(asyncio.CancelledError):
                await monitor

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "condition", ["match", "wrong_branch", "subdirectory", "shared", "timeout"]
)
def test_stopped_worker_requires_its_own_verified_checkout(tmp_path, monkeypatch, condition):
    import subprocess
    from unittest.mock import AsyncMock

    from backlog_harness.dispatch_receipts import DispatchReceipts

    checkout = tmp_path / "saved checkout"
    subprocess.run(["git", "init", "-b", "work/item", str(checkout)], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(checkout),
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "--allow-empty",
            "-m",
            "Saved work",
        ],
        check=True,
    )
    path = checkout / "nested" if condition == "subdirectory" else checkout
    path.mkdir(exist_ok=True)
    item = Item("item", str(path), "other" if condition == "wrong_branch" else "work/item")
    event = ("ready", "item", "unchanged")

    async def scenario():
        receipts = DispatchReceipts(tmp_path)
        receipts.start(event)
        receipts.assigned(event, item)
        receipts.stopped(item.id)
        observer = AsyncMock()
        observer.dispatch_events.return_value = [event]
        h, _, _, _, events = make(work_item_provider=observer, receipts=receipts, capacity=2)
        dispatched = []
        h.dispatch = lambda target, interrupted: dispatched.append((target, interrupted))
        if condition == "shared":
            h.pending.append((Item("other-item", str(path), "work/item"), False))
        if condition == "timeout":

            def stall(*args, **kwargs):
                raise subprocess.TimeoutExpired(args[0], 10)

            monkeypatch.setattr(subprocess, "run", stall)
        await h.evidence_cycle()
        if condition == "match":
            await h.evidence_cycle()
            assert dispatched == [(item, True)]
            assert receipts.route_declined([event]) == [event]
        else:
            assert not dispatched
            (assessment,) = receipts.route_declined([event])
            assert assessment[:2] == ("unblock", "item")
            assert str(path) in assessment[2]
            if condition == "shared":
                assert "other-item" in assessment[2]
            assert receipts.pending_handoffs() == []
            assert [v["reason"] for k, v in events if k == "dispatch_result"]
        assert receipts.route_declined([("ready", "item", "new")]) == [("ready", "item", "new")]

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "state",
    [
        "Blocked",
        "Queued",
        "Waiting",
        "User Action Required",
        "Holding",
        "Awaiting Review",
        "Completed",
        "Abandoned",
        "Superseded",
    ],
)
@pytest.mark.parametrize("tracker", ["local", "access"])
def test_lost_worker_result_preserves_published_state_and_next_owner(tmp_path, state, tracker):
    from unittest.mock import AsyncMock

    from backlog_harness.dispatch_receipts import DispatchReceipts

    async def scenario():
        source = AsyncMock() if tracker == "local" else None
        if source:
            source.item_status.return_value = state
        h, access, launched, _, events = make(work_item_provider=source)
        store = h.recovery_store = DispatchReceipts(tmp_path)
        store.decision_due("one")
        access.status = AsyncMock(return_value=state)
        h.dispatch(access.items[0])
        await asyncio.sleep(0)
        launched[0][2].finish()
        await settle(h)
        assert access.status.await_count == int(tracker == "access")
        assert h.blocked_reported.is_set() == (state == "Blocked")
        assert store.has_recovery("one") == (state == "Blocked")
        assert not h.pending and not h.active and not access.escalated and not access.failures
        assert [fields["state"] for event, fields in events if event == "published_handoff"] == [
            state.lower().replace(" ", "_")
        ]

    asyncio.run(scenario())


def test_same_item_provider_outage_is_reported_once_across_restart(tmp_path):
    from backlog_harness.dispatch_receipts import DispatchReceipts

    async def scenario():
        item = Item("pilot", str(tmp_path / "pilot"), "work/pilot")

        async def failure(target, reason):
            raise RuntimeError("tracker offline")

        for first in (True, False):
            h, access, _, _, events = make(receipts=DispatchReceipts(tmp_path))
            access.failure = failure
            with pytest.raises(RuntimeError, match="tracker offline"):
                await h.provider("failure", item, "cannot start")
            assert sum(event == "provider_error" for event, _ in events) == int(first)

        async def success(target, reason):
            return True

        access.failure = success
        assert await h.provider("failure", item, "cannot start")
        access.failure = failure
        with pytest.raises(RuntimeError):
            await h.provider("failure", item, "cannot start")
        assert [fields["item"] for event, fields in events if event == "provider_error"] == [
            "pilot"
        ]

    asyncio.run(scenario())


def test_decision_publication_outage_retries_without_repeating_errors(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from backlog_harness import dispatch_receipts
    from backlog_harness.dispatch_receipts import DispatchReceipts

    now = 100.0
    monkeypatch.setattr(dispatch_receipts, "time", SimpleNamespace(time=lambda: now))
    h, access, _, _, events = make(receipts=DispatchReceipts(tmp_path), poll_interval=0.001)
    access.escalate = AsyncMock(
        side_effect=[
            OSError("offline"),
            ValueError("readback failed"),
            {"status": "user_action_required", "detail": "Which release should ship?"},
        ]
    )
    asyncio.run(h.failed(access.items[0], "release target unknown", transient=False))
    (event,) = h.recovery_store.pending_writes()

    async def run():
        nonlocal now
        for _ in range(3):
            assert h.recovery_store.start(event)
            await h.recover_evidence(event)
            if h.recovery_store.pending_writes():
                now += 1.0

    asyncio.run(run())
    assert not h.recovery_store.pending_writes()
    assert access.escalate.await_count == 3
    assert [
        (row["operation"], row["item"]) for event, row in events if event == "provider_error"
    ] == [("escalate", "one")]
    assert not h.recovery_store.open_outages()
    assert any(event == "failure_escalation" for event, _ in events)


@pytest.mark.parametrize("fault", ["unavailable", "stale_observation"])
def test_pending_publication_blocks_competing_work_and_outlives_observer_failure(tmp_path, fault):
    from unittest.mock import AsyncMock

    from backlog_harness.dispatch_receipts import DispatchReceipts

    async def scenario():
        store = DispatchReceipts(tmp_path)
        store.save_write("pilot", "release", "revision", "operation", {})
        # Simulate an unprocessed local handoff present before the tracker write began.
        store.enqueue(("merge", "pilot", "prior candidate"))
        tracker = AsyncMock()
        if fault == "unavailable":
            tracker.dispatch_events.side_effect = OSError("observer offline")
        else:
            tracker.dispatch_events.return_value = [
                ("ready", "pilot", "stale"),
                ("epic_check", "release", "prior"),
            ]
        h, access, _, merged, events = make(
            receipts=store, work_item_provider=tracker, epic="release"
        )
        access.unblock = AsyncMock(
            return_value={"status": "success", "detail": "Current handoff inspected"}
        )
        await h.evidence_cycle()
        await h.recovery_job
        assert access.unblock.await_args.kwargs["target"] == "pilot"
        assert not h.preparing and not h.complete and not merged
        assert ("dispatch_observer_failed" in [key for key, _ in events]) == (
            fault == "unavailable"
        )

    asyncio.run(scenario())


@pytest.mark.parametrize("result", ["failed"])
def test_integration_failure_keeps_named_handoff_for_reconciliation(tmp_path, result):
    from unittest.mock import AsyncMock

    from backlog_harness.dispatch_receipts import DispatchReceipts

    async def scenario():
        store = DispatchReceipts(tmp_path)
        event = ("merge", "pilot", "refs/heads/work/pilot abc")
        store.start(event)
        h, *_ = make(receipts=store)
        agent = Agent(Outcome("failed") if result == "failed" else None, stopped=True)
        h.merge = (
            AsyncMock(side_effect=OSError("integration unavailable"))
            if result == "exception"
            else AsyncMock(return_value=agent)
        )
        await h.integrate_evidence(event)
        (handoff,) = store.pending_handoffs()
        assert handoff[:2] == ("reconcile", "pilot") and event[2] in handoff[2]
        if result != "exception":
            assert agent.killed
        assert h.wake.is_set()

    asyncio.run(scenario())


def test_observation_of_closed_epic_restores_completion_without_another_agent(tmp_path):
    from unittest.mock import AsyncMock

    from backlog_harness.dispatch_receipts import DispatchReceipts

    async def scenario():
        event = ("epic_check", "release", "complete revision")
        store = DispatchReceipts(tmp_path)
        store.start(event)
        store.finish(event, "complete")
        tracker = AsyncMock()
        tracker.dispatch_events.return_value = [event]
        h, access, *_ = make(receipts=store, work_item_provider=tracker, epic="release")
        access.epic_complete = AsyncMock()
        await h.evidence_cycle()
        assert h.complete
        access.epic_complete.assert_not_awaited()

    asyncio.run(scenario())


def test_tracker_upgrade_separates_worker_retries_from_blocker_assessments(tmp_path):
    import sqlite3
    from contextlib import closing

    from backlog_harness.dispatch_receipts import DispatchReceipts

    with closing(sqlite3.connect(tmp_path / "dispatch-receipts.sqlite3")) as db, db:
        db.execute(
            "CREATE TABLE recovery_attempts(item TEXT PRIMARY KEY, attempts INTEGER NOT NULL,"
            "error_reported INTEGER NOT NULL DEFAULT 0)"
        )
        db.execute("INSERT INTO recovery_attempts VALUES('repair',1,1)")
    store = DispatchReceipts(tmp_path)
    assert store.reserve_worker_retry("repair") == 1
    restarted = DispatchReceipts(tmp_path)
    assert restarted.reserve_worker_retry("repair") == 2
    assert store.reserve_worker_retry("repair") is None
    assert store.reserve_worker_retry("other") == 1
    restarted.clear_worker_retries("repair")
    assert store.reserve_worker_retry("repair") == 1
    assert not store.decision_due("repair")  # The second assessment remains available.
    assert store.decision_due("repair")
    assert not store.report_recovery_error("repair")
    assert store.reserve_worker_retry("other") == 2


@pytest.mark.parametrize("reason", ["wrong_item", "error", "timeout"])
def test_uncertain_preparation_checks_the_named_item_before_recovery(tmp_path, reason):
    from unittest.mock import AsyncMock

    from backlog_harness.dispatch_receipts import DispatchReceipts

    async def scenario():
        store = DispatchReceipts(tmp_path)
        ready = ("ready", "pilot", "revision")
        tracker = AsyncMock()
        tracker.dispatch_events.return_value = [ready]
        tracker.item_status.return_value = "ready"
        h, access, launched, *_ = make(receipts=store, work_item_provider=tracker)
        if reason == "wrong_item":
            access.ready = AsyncMock(return_value=[Item("other", str(tmp_path), "work/other")])
        else:
            access.ready = AsyncMock(
                side_effect=OSError("unavailable") if reason == "error" else TimeoutError()
            )
        access.reconcile = AsyncMock(
            return_value={"status": "success", "detail": "No assignment exists"}
        )
        await h.cycle()
        await asyncio.gather(*h.preparing.values())
        assert not launched
        (reconcile,) = store.pending_handoffs()
        assert reconcile[:2] == ("reconcile", "pilot")
        assert "revision:" in reconcile[2]
        await h.cycle()
        await h.recovery_job
        access.reconcile.assert_awaited_once_with("pilot", reconcile[2])
        assert not store.pending_handoffs() and not launched
        (assessment,) = store.route_declined([ready])
        assert assessment[:2] == ("unblock", "pilot") and "No assignment exists" in assessment[2]

    asyncio.run(scenario())


@pytest.mark.parametrize("pause", [True, False], ids=["pause", "capacity-reduced"])
def test_named_assignment_is_preserved_if_admission_changes_while_preparing(tmp_path, pause):
    from unittest.mock import AsyncMock

    from backlog_harness.dispatch_receipts import DispatchReceipts

    async def scenario():
        entered, finish = asyncio.Event(), asyncio.Event()
        store = DispatchReceipts(tmp_path)
        event = ("ready", "pilot", "version")
        tracker = AsyncMock()
        tracker.dispatch_events.return_value = [event]
        h, access, launched, *_ = make(receipts=store, work_item_provider=tracker, capacity=2)
        assigned = Item("pilot", str(tmp_path / "pilot"), "work/pilot")

        async def prepare(*args, **kw):
            entered.set()
            await finish.wait()
            return [assigned]

        access.ready = prepare
        await h.evidence_cycle()
        await entered.wait()
        if pause:
            h.pause()
        else:
            h.dispatch(Item("busy", str(tmp_path / "busy"), "work/busy"))
            h.capacity = 1
        finish.set()
        await asyncio.gather(*h.preparing.values())
        assert h.pending == [(assigned, False)]
        assert all(item.id != "pilot" for item, _, _ in launched)
        if pause:
            h.resume()
        else:
            h.capacity = 2
        tracker.dispatch_events.return_value = []
        await h.cycle()
        await asyncio.sleep(0)
        assert [item for item, _, _ in launched].count(assigned) == 1
        for _, _, agent in launched:
            agent.finish(Outcome("blocked"))
            agent.id = "id"
        tracker.item_status.return_value = "blocked"
        await settle(h)

    asyncio.run(scenario())


def test_reaffirmed_ready_revision_schedules_once_without_a_tracker_edit(tmp_path):
    from unittest.mock import AsyncMock

    from backlog_harness.dispatch_receipts import DispatchReceipts

    async def scenario():
        store = DispatchReceipts(tmp_path)
        ready = ("ready", "pilot", "same")
        store.start(ready)
        store.exclude(ready, "Original checkout was busy")
        tracker = AsyncMock()
        tracker.dispatch_events.return_value = [ready]
        h, access, *_ = make(receipts=store, work_item_provider=tracker)
        access.unblock = AsyncMock(
            return_value={
                "status": "success",
                "retry_ready_revision": "same",
                "detail": "Checkout available",
                "recovery_state": "Ready",
            }
        )
        access.ready = AsyncMock(return_value=[])
        await h.cycle()
        await h.recovery_job
        assert store.route_declined([ready]) == [ready]
        await h.cycle()
        await asyncio.gather(*h.preparing.values())
        access.ready.assert_awaited_once()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "fault",
    [
        "moved",
        "invalid_checkpoint",
        "contradiction",
        "read_failed",
        "missing_reader",
        "delivery_error",
    ],
)
@pytest.mark.parametrize("check_result", ["checked", "unavailable", "refused"])
def test_stopped_assignment_with_unconfirmed_outcome_never_strands_ready_revision(
    tmp_path, fault, check_result
):
    from unittest.mock import AsyncMock

    from backlog_harness.dispatch_receipts import DispatchReceipts
    from backlog_harness.engine import Checkpoint

    async def scenario():
        ready = ("ready", "pilot", "revision")
        item = Item("pilot", str(tmp_path / "unavailable-worktree"), "work/pilot")
        store = DispatchReceipts(tmp_path)
        tracker = AsyncMock()
        tracker.dispatch_events.return_value = [ready]
        h, access, launched, *_ = make(receipts=store, work_item_provider=tracker)
        store.start(ready)
        store.assigned(ready, item)
        h.assigned_revisions[item.id] = ready[2]
        h.dispatch(
            item, interrupted=Checkpoint("missing", "Verify output") if fault == "moved" else False
        )
        await asyncio.sleep(0)
        if fault == "moved":
            assert not launched
        else:
            agent = launched[0][2]
            agent.id = "worker-id"
            if fault == "delivery_error":
                tracker.item_status.return_value = None
                access.status = AsyncMock(side_effect=OSError("Tracker unavailable"))
                agent.finish()
            elif fault == "invalid_checkpoint":
                agent.finish(Outcome("checkpoint", detail="unknown Resume verification"))
            else:
                if fault == "read_failed":
                    tracker.item_status.side_effect = ValueError("Invalid readback")
                elif fault == "missing_reader":
                    tracker.item_status = None
                else:
                    tracker.item_status.return_value = "ready"
                agent.finish(Outcome("blocked"))
        await asyncio.gather(*(v.task for v in h.active.values()), return_exceptions=True)
        h.reap()
        (check,) = store.pending_handoffs()
        assert check == store.stopped_assignment_checks()["pilot"]
        if launched:
            assert launched[0][2].killed
        # Reopen the saved database and use normal admission to complete the check.
        restarted = DispatchReceipts(tmp_path)
        restarted.recover()
        h, access, launched, *_ = make(receipts=restarted, work_item_provider=tracker)
        access.ready = AsyncMock(return_value=[])
        if fault == "read_failed":
            tracker.item_status.side_effect = None
        if tracker.item_status is not None:
            tracker.item_status.return_value = "ready"
        access.reconcile = AsyncMock(
            return_value={
                "status": "failed" if check_result == "refused" else "success",
                "detail": "Workspace needs inspection",
            }
        )
        if check_result == "unavailable":
            access.reconcile.side_effect = TimeoutError()
        await h.cycle()
        await h.recovery_job
        assert not restarted.stopped_assignment_checks()
        assert not launched and not restarted.pending_handoffs()
        access.ready.assert_not_awaited()
        assert restarted.route_declined([ready])[0][:2] == ("unblock", "pilot")
        newer = ("ready", "pilot", "revised")
        assert restarted.route_declined([newer]) == [newer]

    asyncio.run(scenario())


@pytest.mark.parametrize("outside", [False, True])
def test_scoped_observer_failure_only_resumes_pending_publication_inside_its_scope(
    tmp_path, outside
):
    from unittest.mock import AsyncMock

    from backlog_harness.dispatch_receipts import DispatchReceipts

    async def scenario():
        store = DispatchReceipts(tmp_path)
        if outside:
            store.save_write("inside", "release", "block", "op", {})
        tracker = AsyncMock()
        tracker.dispatch_events.side_effect = OSError("Observer unavailable")
        h, access, *_ = make(receipts=store, work_item_provider=tracker, epic="release")
        access.unblock = AsyncMock()
        with pytest.raises(OSError, match="Observer unavailable"):
            await h.evidence_cycle(outside=outside)
        access.unblock.assert_not_awaited()

    asyncio.run(scenario())


def test_extra_capacity_can_prepare_outside_work_but_does_not_assess_outside_blockers(tmp_path):
    from unittest.mock import AsyncMock

    from backlog_harness.dispatch_receipts import DispatchReceipts

    async def scenario():
        tracker = AsyncMock()
        tracker.dispatch_events.side_effect = [
            [],
            [("unblock", "outside-blocker", "blocked"), ("ready", "outside-ready", "ready")],
        ]
        h, access, *_ = make(
            receipts=DispatchReceipts(tmp_path), epic="release", work_item_provider=tracker
        )
        access.ready = AsyncMock(return_value=[])
        access.unblock = AsyncMock()
        await h.cycle()
        await asyncio.gather(*h.preparing.values())
        assert [call.kwargs["outside"] for call in tracker.dispatch_events.await_args_list] == [
            False,
            True,
        ]
        assert access.ready.await_args.kwargs["target"] == "outside-ready"
        access.unblock.assert_not_awaited()

    asyncio.run(scenario())


def test_pause_during_observation_honors_pause_before_any_assignment(tmp_path):
    from unittest.mock import AsyncMock

    from backlog_harness.dispatch_receipts import DispatchReceipts

    async def scenario():
        tracker = AsyncMock()
        h, access, *_ = make(receipts=DispatchReceipts(tmp_path), work_item_provider=tracker)

        async def observe(**query):
            h.pause()
            return [("ready", "pilot", "revision")]

        tracker.dispatch_events.side_effect = observe
        access.ready = AsyncMock()
        await h.cycle()
        assert h.paused and not h.preparing
        access.ready.assert_not_awaited()

    asyncio.run(scenario())


def test_unknown_worker_ownership_requires_reconciliation_without_replacement(tmp_path):
    from unittest.mock import AsyncMock

    from backlog_harness.dispatch_receipts import DispatchReceipts

    async def scenario():
        for tracked in (False, True):
            store = DispatchReceipts(tmp_path) if tracked else None
            h, access, _, _, events = make(receipts=store)
            h.launch = AsyncMock(side_effect=OSError("Worker creation was interrupted"))
            access.failure = AsyncMock(side_effect=ValueError("Tracker unavailable"))
            item = access.items[0]
            if not tracked:
                # A task-level reader failure can escape the adapter before ownership is known.
                h.deliver = AsyncMock(side_effect=OSError("ownership unknown"))
            h.dispatch(item)
            await asyncio.gather(h.active[item.id].task, return_exceptions=True)
            if not tracked:
                with pytest.raises(OSError, match="ownership unknown"):
                    h.reap()
            else:
                h.reap()
                assert store.stopped_assignment_checks() == {}
                (check,) = store.pending_handoffs()
                assert check[:2] == ("reconcile", item.id)
                assert "Tracker unavailable" in check[2]
                assert any(event == "delivery_requires_reconciliation" for event, _ in events)
            assert not h.pending

    asyncio.run(scenario())


@pytest.mark.parametrize("publication", ["no_assignment", "prepared"])
def test_count_only_ready_handoff_is_rechecked_or_dispatched_before_general_selection(
    tmp_path, publication
):
    from unittest.mock import AsyncMock

    from backlog_harness.dispatch_receipts import DispatchReceipts

    async def scenario():
        h, access, launched, *_ = make()
        store = h.recovery_store = DispatchReceipts(tmp_path)
        store.ready_handoff("pilot", "release", "v1")
        item = Item("pilot", str(tmp_path / "pilot"), "work/pilot")
        access.ready = AsyncMock(side_effect=[[item] if publication == "prepared" else [], []])
        await h.cycle()
        await asyncio.sleep(0)
        assert access.ready.await_args_list[0].kwargs["target"] == "pilot"
        if publication == "prepared":
            assert store.ready_handoffs() == []
            assert launched[0][0] == item
            launched[0][2].finish(Outcome("blocked"))
            await settle(h)
        else:
            (row,) = store.ready_handoffs("release")
            assert row == ("pilot", "v1", "No assignment was returned.")
            assert not launched and h.blocked_reported.is_set()

    asyncio.run(scenario())


def test_ambiguous_question_acknowledgement_preserves_original_pending_request(tmp_path):
    from unittest.mock import AsyncMock

    from backlog_harness.dispatch_receipts import DispatchReceipts

    async def scenario():
        store = DispatchReceipts(tmp_path)
        h, access, _, _, events = make(receipts=store, poll_interval=0.001)
        item = access.items[0]
        await h.escalate(item, "Original worker could not open the release")
        original = store.saved_write(item.id)
        await h.escalate(item, "Duplicate notification")
        assert store.saved_write(item.id) == original
        access.escalate = AsyncMock(
            return_value={"status": "failed", "detail": "Could not confirm"}
        )
        (event,) = store.pending_writes()
        assert store.start(event) and not await h.recover_evidence(event)
        assert store.saved_write(item.id) == original
        assert not any(name == "failure_escalation" for name, _ in events)
        assert any(name == "provider_error" for name, _ in events)

    asyncio.run(scenario())


def test_in_process_escalation_retries_an_unavailable_writer():
    from unittest.mock import AsyncMock

    h, access, _, _, events = make(poll_interval=0.001)
    access.escalate = AsyncMock(
        side_effect=[
            TimeoutError(),
            {"status": "user_action_required", "detail": "Choose a target."},
        ]
    )
    asyncio.run(h.escalate(access.items[0], "Cannot continue"))
    assert [key for key, _ in events] == ["provider_error", "failure_escalation"]


def test_lost_worker_result_falls_back_to_named_read_when_local_tracker_is_unavailable(tmp_path):
    from unittest.mock import AsyncMock

    from backlog_harness.dispatch_receipts import DispatchReceipts

    async def scenario():
        tracker = AsyncMock()
        tracker.item_status.side_effect = OSError("Read failed")
        h, access, launched, _, events = make(
            receipts=DispatchReceipts(tmp_path), work_item_provider=tracker
        )
        access.status = AsyncMock(return_value="blocked")
        h.dispatch(access.items[0])
        await asyncio.sleep(0)
        launched[0][2].finish()
        await settle(h)
        assert h.blocked_reported.is_set()
        assert any(name == "status_read_failed" for name, _ in events)
        access.status.assert_awaited_once()

    asyncio.run(scenario())


def test_scheduling_ready_work_does_not_start_a_second_integrator(tmp_path):
    from unittest.mock import AsyncMock

    from backlog_harness.dispatch_receipts import DispatchReceipts

    async def scenario():
        tracker = AsyncMock()
        tracker.dispatch_events.return_value = [
            ("merge", "other", "candidate"),
            ("ready", "pilot", "r1"),
        ]
        h, access, *_ = make(receipts=DispatchReceipts(tmp_path), work_item_provider=tracker)
        h.merge_job = asyncio.create_task(asyncio.Event().wait())
        h.merging_item = "first"
        h.merge = AsyncMock()
        access.ready = AsyncMock(return_value=[])
        await h.evidence_cycle()
        await asyncio.gather(*h.preparing.values())
        h.merge.assert_not_awaited()
        assert access.ready.await_args.kwargs["target"] == "pilot"
        h.merge_job.cancel()
        await asyncio.gather(h.merge_job, return_exceptions=True)

    asyncio.run(scenario())


def test_resume_losing_the_saved_assignment_does_not_launch_a_worker(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock

    from backlog_harness.dispatch_receipts import DispatchReceipts

    async def scenario():
        event = ("ready", "pilot", "version")
        item = Item("pilot", str(tmp_path), "work/pilot")
        store = DispatchReceipts(tmp_path)
        store.start(event)
        store.assigned(event, item)
        store.stopped(item.id)
        tracker = AsyncMock()
        tracker.dispatch_events.return_value = [event]
        h, _, launched, *_ = make(receipts=store, work_item_provider=tracker)

        def rechecked(other):
            assert other == item
            # Another assignment owner won between observation and reservation.
            assert DispatchReceipts(tmp_path).resume_stopped(event)
            return "revision"

        monkeypatch.setattr("backlog_harness.engine.branch_revision", rechecked)
        await h.evidence_cycle()
        assert not launched and not h.active and not h.preparing

    asyncio.run(scenario())


def test_already_stopped_controller_never_opens_an_admission_or_recovery_pass():
    from unittest.mock import AsyncMock

    async def scenario():
        h, *_ = make()
        h.stopping = True
        h.cycle = h.check_blocked = h.merge = AsyncMock()
        await asyncio.gather(h.blocked_checks(), h.schedule(None), h.merges())
        h.cycle.assert_not_awaited()

    asyncio.run(scenario())


def test_count_monitor_closes_after_final_inventory_response():
    from unittest.mock import AsyncMock

    async def scenario():
        h, *_ = make()

        async def check(previous):
            if previous is None:
                return 1
            h.stopping = True
            return None

        h.check_blocked = AsyncMock(side_effect=check)
        await asyncio.wait_for(h.blocked_checks(), 1)
        assert [call.args for call in h.check_blocked.await_args_list] == [(None,), (1,)]

    asyncio.run(scenario())


@pytest.mark.parametrize("change", ["pause", "assigned"])
def test_next_recovery_candidate_is_revalidated_after_assessing_another_item(tmp_path, change):
    from unittest.mock import AsyncMock

    from backlog_harness.dispatch_receipts import DispatchReceipts

    async def scenario():
        h, access, launched, *_ = make()
        h.recovery_store = DispatchReceipts(tmp_path)
        access.blocked_items = AsyncMock(
            return_value=[{"id": k, "revision": "v1"} for k in ("first", "second")]
        )

        async def assess(**kwargs):
            assert kwargs["target"] == "first"
            if change == "pause":
                h.pause()
            else:
                h.dispatch(Item("second", str(tmp_path / "second"), "work/second"))
            return {"status": "success", "detail": "Moved", "recovery_state": "Waiting"}

        access.unblock = AsyncMock(side_effect=assess)
        await h.check_blocked()
        assert access.unblock.await_count == 1
        if change == "assigned":
            await asyncio.sleep(0)
            launched[0][2].finish(Outcome("blocked"))
            await settle(h)

    asyncio.run(scenario())


def test_full_delivery_slot_leaves_the_second_verified_handoff_available(tmp_path):
    from unittest.mock import AsyncMock

    from backlog_harness.dispatch_receipts import DispatchReceipts

    async def scenario():
        h, access, launched, *_ = make(capacity=1)
        store = h.recovery_store = DispatchReceipts(tmp_path)
        for key in ("first", "second"):
            store.ready_handoff(key, None, "v1")
        item = Item("first", str(tmp_path / "first"), "work/first")
        access.ready = AsyncMock(return_value=[item])
        await h.cycle()
        await asyncio.sleep(0)
        assert store.ready_handoffs() == [("second", "v1", None)]
        assert [i for i, _, _ in launched] == [item]
        access.ready.assert_awaited_once()
        launched[0][2].finish(Outcome("blocked"))
        await settle(h)

    asyncio.run(scenario())


@pytest.mark.parametrize("same_epic", [True, False])
def test_pending_write_and_stopped_assignment_check_do_not_deadlock_or_escape_scope(
    tmp_path, same_epic
):
    from unittest.mock import AsyncMock

    from backlog_harness.dispatch_receipts import DispatchReceipts

    async def scenario():
        store = DispatchReceipts(tmp_path)
        item = Item("pilot", str(tmp_path), "work/pilot")
        ready = ("ready", item.id, "ready-v1")
        store.start(ready)
        store.assigned(ready, item)
        store.enqueue(("merge", item.id, "older candidate"))
        store.check_stopped_assignment(item.id, ready[2], "Unconfirmed checkpoint")
        store.save_write(item.id, "release" if same_epic else "other", "apply question", "op", {})
        tracker = AsyncMock()
        tracker.dispatch_events.return_value = [ready]
        h, access, *_ = make(receipts=store, work_item_provider=tracker, epic="release")

        async def publish(**kw):
            assert kw["evidence"] == "apply question"
            store.finish_write(item.id, "op")
            return {
                "status": "success",
                "detail": "Question recorded",
                "recovery_state": "User Action Required",
            }

        access.unblock = AsyncMock(side_effect=publish)
        access.reconcile = AsyncMock(
            return_value={"status": "success", "detail": "Latest decision preserved"}
        )
        access.ready = AsyncMock(return_value=[])
        await h.evidence_cycle(outside=True)
        assert h.recovery_job is None
        await h.evidence_cycle()
        if same_epic:
            await h.recovery_job
            access.unblock.assert_awaited_once()
            access.reconcile.assert_not_awaited()
            assert store.stopped_assignment_checks()
            tracker.dispatch_events.return_value = []
            tracker.item_status.return_value = "user_action_required"
            await h.evidence_cycle()
            await h.recovery_job
            assert not store.pending_writes() and not store.stopped_assignment_checks()
            assert h.merge_job is None
        else:
            assert h.recovery_job is None and store.saved_write(item.id)
        access.ready.assert_not_awaited()

    asyncio.run(scenario())


@pytest.mark.parametrize("observed", [False, True])
def test_cancelled_launch_preserves_workspace_and_retry_budget(tmp_path, observed):
    from backlog_harness.dispatch_receipts import DispatchReceipts

    store = DispatchReceipts(tmp_path)
    item = Item("one", str(tmp_path), "one")
    ready = ("ready", item.id, "version")
    store.start(ready)
    store.assigned(ready, item)
    h, access, launched, _, events = make(receipts=store if observed else None)
    h.recovery_store = store
    h.stopping = True
    access.restore_workers = lambda: [("unstarted", item.id, item.worktree, item.branch, 0)]
    released = []
    access.release_worker = released.append
    asyncio.run(h.run())
    assert released == ["unstarted"]
    assert not h.active and not launched and not access.failures
    assert (
        "unlaunched_assignment_released",
        {"item": item.id, "invocation": "unstarted"},
    ) in events
    if observed:
        assert store.stopped_workspace(ready) == f"{item.branch} {item.worktree}"
    assert store.reserve_worker_retry(item.id) == 1


@pytest.mark.parametrize("observed", [False, True])
def test_stopped_restored_worker_routes_missing_handoff_without_relaunch(
    tmp_path, observed, monkeypatch
):
    from backlog_harness.dispatch_receipts import DispatchReceipts
    from backlog_harness.engine import Attempt

    store = DispatchReceipts(tmp_path)
    item = Item("lost", str(tmp_path), "work/lost")
    ready = ("ready", item.id, "original")
    store.start(ready)
    store.assigned(ready, item)
    h, access, launched, _, _ = make(receipts=store if observed else None)
    h.recovery_store = store
    access.current_status = "Blocked"
    access.restored_delivery_succeeded = lambda _: False
    h.assigned_revisions[item.id] = store.assigned_revision(item, item.worktree)
    assert store.assigned_revision(item, str(tmp_path / "other")) is None
    monkeypatch.setattr("backlog_harness.engine.group_alive", lambda _: False)
    released = []
    access.release_worker = released.append

    async def scenario():
        task = asyncio.create_task(h.observe_restored_worker(item, "lost-worker", 100))
        h.active[item.id] = Attempt(item, task, restored_invocation="lost-worker", restored_pid=100)
        await settle(h)

    asyncio.run(scenario())
    assert released == ["lost-worker"] and not launched
    if observed:
        assert store.stopped_assignment_checks()[item.id][0] == "reconcile"
    else:
        assert h.blocked_reported.is_set()


def test_cancelling_an_unconfirmed_launch_preserves_its_owner_for_restart(tmp_path):
    from backlog_harness.dispatch_receipts import DispatchReceipts

    async def scenario():
        store = DispatchReceipts(tmp_path)
        h, access, _, _, _ = make(receipts=store)
        entered = asyncio.Event()
        released = []
        access.release_worker = released.append

        async def launch(*_):
            entered.set()
            await asyncio.Event().wait()

        h.launch = launch
        h.dispatch(access.items[0])
        await entered.wait()
        attempt = h.active["one"]
        attempt.task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await attempt.task
        assert not released and not store.pending_handoffs()

    asyncio.run(scenario())


def test_pending_publication_precedes_restored_review_and_failed_merge_is_checked(tmp_path):
    from backlog_harness.dispatch_receipts import DispatchReceipts

    async def scenario():
        h, access, _, _, _ = make(merge_interval=0.1)
        store = h.recovery_store = DispatchReceipts(tmp_path)
        original = ("merge", "one", "saved-handoff")
        store.enqueue(original)
        store.save_write("one", None, "write", "operation", {})
        passes = []

        async def merge(**fields):
            passes.append(fields)
            if "target" in fields:
                return Agent(Outcome("failed"), stopped=True)
            h.stopping = True
            return Agent(Outcome("success"), stopped=True)

        h.merge = merge
        await h.merges()
        assert store.pending_handoffs() == [original]
        store.finish_write("one", "operation")
        h.stopping = False
        await h.merges()
        (next_check,) = store.pending_handoffs()
        assert next_check[:2] == ("reconcile", "one")
        assert store.review_items() == {"one"}
        observed = []

        async def reconcile(target, evidence):
            observed.append((target, evidence))
            return {"status": "success", "detail": "Candidate checked and published"}

        from unittest.mock import AsyncMock

        access.reconcile = reconcile
        access.blocked_items = AsyncMock(return_value=[])
        h.stopping = False
        await h.check_blocked()
        assert observed == [next_check[1:]]
        assert not store.review_items()
        assert passes.count({"target": "one", "evidence": "saved-handoff"}) == 1

    asyncio.run(scenario())


def test_stopped_worker_tracker_outage_frees_the_only_slot_for_independent_work(tmp_path):
    from unittest.mock import AsyncMock

    from backlog_harness.dispatch_receipts import DispatchReceipts

    async def scenario():
        h, access, launched, _, events = make(poll_interval=0.01, unblock_timeout=0.1)
        h.recovery_store = DispatchReceipts(tmp_path)
        access.blocked_items = AsyncMock(return_value=[])
        access.status = AsyncMock(side_effect=OSError("worker tracker offline"))
        await started(h)
        launched[0][2].finish()
        await asyncio.wait({h.active["one"].task}, timeout=0.3)
        h.reap()
        assert "one" not in h.active
        assert h.recovery_store.review_items() == {"one"}
        assert h.blocked_reported.is_set()
        access.items = [Item("two", "/two", "two")]
        await started(h)
        assert launched[-1][0].id == "two" and "one" in access.queries[-1][3]
        access.reconcile = AsyncMock(
            return_value={"status": "success", "detail": "Confirmed the published decision."}
        )
        await h.check_blocked()
        access.reconcile.assert_awaited_once()
        assert not h.recovery_store.review_items()
        assert len([e for e, _ in events if e == "provider_error"]) == 1
        launched[-1][2].finish(Outcome("waiting"))
        await settle(h)

    asyncio.run(scenario())


def test_waiting_assignment_check_keeps_its_deadline_and_incident_after_restart(tmp_path):
    from unittest.mock import AsyncMock

    from backlog_harness.dispatch_receipts import DispatchReceipts

    async def scenario():
        store = DispatchReceipts(tmp_path)
        event = ("reconcile", "lost", "Stopped worker, tracker handoff unknown")
        store.enqueue(event)
        h, access, _, _, _ = make(blocked_interval=900, poll_interval=0.02)
        h.recovery_store = store
        access.blocked_items = AsyncMock(return_value=[])
        access.reconcile = AsyncMock(side_effect=OSError("tracker read unavailable"))
        await h.check_blocked()
        assert h.blocked_retry_delay is not None
        assert store.review_items() == {"lost"}
        other, access, _, _, events = make(blocked_interval=900, poll_interval=0.02)
        other.recovery_store = store
        other.outages = store.open_outages()
        access.blocked_items = AsyncMock(return_value=[])
        access.reconcile = AsyncMock(side_effect=OSError("tracker still unavailable"))
        await other.check_blocked()
        assert other.blocked_retry_delay is not None and other.blocked_retry_delay <= 0.02
        await asyncio.sleep(0.025)
        await other.check_blocked()
        access.reconcile.assert_awaited_once()
        assert not any(name == "dispatch_error" for name, _ in events)
        other.work_item_provider = type(
            "LocalReader",
            (),
            {
                "item_status": AsyncMock(return_value="completed"),
                "blocked_items": AsyncMock(return_value=[]),
            },
        )()
        await asyncio.sleep(0.025)
        await other.check_blocked()
        assert not store.review_items() and not store.open_outages()
        access.reconcile.assert_awaited_once()

    asyncio.run(scenario())


def test_current_blocker_supersedes_an_unfinished_count_mode_assignment_check(tmp_path):
    from unittest.mock import AsyncMock

    from backlog_harness.dispatch_receipts import DispatchReceipts

    async def scenario():
        h, access, _, _, _ = make()
        store = h.recovery_store = DispatchReceipts(tmp_path)
        stale = ("reconcile", "one", "Previous attempt stopped")
        store.enqueue(stale)
        store.start(stale)
        store.finish(stale, "Old check unavailable", recheck_in=900)

        async def blocked_items(*, epic, excluded):
            return [] if "one" in excluded else [{"id": "one", "revision": "current"}]

        access.blocked_items = blocked_items
        access.reconcile = AsyncMock(side_effect=AssertionError("Obsolete check must not run"))
        access.unblock = AsyncMock(
            return_value={
                "status": "success",
                "recovery_state": "User Action Required",
                "detail": "Confirmed the question on the tracker.",
            }
        )
        await h.check_blocked()
        access.unblock.assert_awaited_once()
        assert access.unblock.await_args.kwargs["evidence"] == "current"
        assert not store.review_items() and not store.pending_assignment_checks()

    asyncio.run(scenario())


def test_restart_adopts_one_existing_failed_preparation_check(tmp_path):
    from backlog_harness.dispatch_receipts import DispatchReceipts

    store = DispatchReceipts(tmp_path)
    ready = ("ready", "repair", "rev1")
    failed = ("reconcile", "repair", "Interrupted preparation rev1: model stopped")
    duplicate = ("reconcile", "repair", "Interrupted ready rev1 ")
    assert store.start(ready)
    store.enqueue(failed)
    store.enqueue(duplicate)
    store.finish(failed, "old retry", recheck_in=900)

    store.recover()
    store.recover()
    assert store.pending_handoffs() == [failed]
    assert store.stopped_assignment_checks() == {"repair": failed}
    assert store.start(failed)
    store.finish_reconciliation(failed, "Could not confirm assignment")
    assert store.pending_handoffs() == []
    (event,) = store.route_declined([ready])
    assert event[:2] == ("unblock", "repair")
    assert "model stopped" in event[2] and "Could not confirm assignment" in event[2]


def test_named_count_mode_integration_does_not_trigger_an_extra_backlog_scan(tmp_path):
    from backlog_harness.dispatch_receipts import DispatchReceipts

    async def scenario():
        h, _, _, _, _ = make(merge_interval=30)
        store = h.recovery_store = DispatchReceipts(tmp_path)
        calls = []
        first_scan = asyncio.Event()

        async def merge(**fields):
            calls.append(fields)
            if fields.get("target") == "one":
                h.complete = True
            else:
                first_scan.set()
            return Agent(Outcome("success"), stopped=True)

        h.merge = merge
        loop = asyncio.create_task(h.merges())
        await asyncio.wait_for(first_scan.wait(), 2)
        store.enqueue(("merge", "one", "successful-developer"))
        h.merge_requested.set()
        await asyncio.wait_for(loop, 2)
        assert calls == [{}, {"target": "one", "evidence": "successful-developer"}]
        assert store.pending_handoffs() == []

    asyncio.run(scenario())


@pytest.mark.parametrize("handoff", ["merge", "recovered-ready"])
def test_count_mode_rechecks_new_ownership_before_launch(tmp_path, handoff):
    from backlog_harness.dispatch_receipts import DispatchReceipts

    async def scenario():
        h, access, launched, _, _ = make()
        store = h.recovery_store = DispatchReceipts(tmp_path)

        async def ready(*args, **kwargs):
            if handoff == "merge":
                store.enqueue(("merge", "one", "saved-worker"))
            else:
                store.ready_handoff("one", None, "new-revision")
            return [Item("one", "/one", "one")]

        access.ready = ready
        with pytest.raises(ValueError, match="active item"):
            await h.fill()
        assert not h.active and not launched

    asyncio.run(scenario())


@pytest.mark.parametrize("restored", [False, True])
def test_counted_worker_question_is_saved_before_release(tmp_path, monkeypatch, restored):
    from backlog_harness.dispatch_receipts import DispatchReceipts
    from backlog_harness.engine import Attempt

    async def scenario():
        h, access, launched, _, _ = make()
        item = access.items[0]
        store = h.recovery_store = DispatchReceipts(tmp_path)
        invocation = "e" * 32
        expected = [("reconcile", item.id, invocation)]
        released = []

        def release(worker):
            assert store.pending_assignment_checks() == expected
            released.append(worker)

        access.release_worker = release
        if restored:
            access.restored_delivery_succeeded = lambda key: False
            access.worker_result = lambda key: ("user_action_required", 1)
            monkeypatch.setattr("backlog_harness.engine.group_alive", lambda pid: False)
            work = asyncio.create_task(h.observe_restored_worker(item, invocation, 100))
            h.active[item.id] = Attempt(item, work, restored_invocation=invocation)
        else:
            h.dispatch(item)
            await asyncio.sleep(0)
            worker = launched[0][2]
            worker.question_binding = {"worker_base": "a" * 40, "main_base": "b" * 40}
            worker.id = invocation
            worker.finish(Outcome("user_action_required"))
        await settle(h)
        assert released == [invocation] and h.blocked_reported.is_set()
        assert DispatchReceipts(tmp_path).pending_assignment_checks() == expected

    asyncio.run(scenario())


def test_all_failed_inventory_counts_must_recover_before_another_incident(tmp_path):
    from backlog_harness.dispatch_receipts import DispatchReceipts

    controller, _, _, _, first = make(receipts=DispatchReceipts(tmp_path))
    controller.tracker_health("ready_count_failed", "tracker unavailable", outside=True)
    controller.tracker_health("ready_count_failed", "tracker unavailable")
    controller.tracker_health("blocked_count_failed", "tracker unavailable")
    assert len(first) == 1 and first[0][1]["outside"] is True

    resumed, _, _, _, again = make(receipts=DispatchReceipts(tmp_path))
    resumed.tracker_health("ready_count_failed")
    resumed.tracker_health("blocked_count_failed")
    resumed.tracker_health("blocked_count_failed", "still unavailable")
    assert not again
    resumed.tracker_health("ready_count_failed", outside=True)
    resumed.tracker_health("blocked_count_failed")
    resumed.tracker_health("blocked_count_failed", "second interruption")
    assert [event for event, _ in again] == ["blocked_count_failed"]


@pytest.mark.parametrize("same_branch", [True, False])
def test_reattached_checkpoint_uses_saved_launch_and_current_branch(
    tmp_path, monkeypatch, same_branch
):
    import json
    from types import SimpleNamespace

    from backlog_harness.dispatch_receipts import DispatchReceipts
    from backlog_harness.engine import CheckAssignment, Checkpoint
    from backlog_harness.process import Agents

    store = DispatchReceipts(tmp_path)
    h, _, *_ = make(receipts=store)
    h.access = Agents({"state": str(tmp_path)}, lambda *args, **kwargs: None)
    item = Item("one", str(tmp_path), "codex/one")
    base, tip = "a" * 40, "b" * 40
    folder = tmp_path / "invocation"
    folder.mkdir()
    (folder / "request.json").write_text(
        json.dumps(
            {
                "role": "development",
                "item": item.__dict__,
                "allow_checkpoint": True,
                "question_binding": {"worker_base": base},
            }
        )
    )
    (folder / "worker-exit").write_text("0")
    (folder / "result.json").write_text(
        json.dumps({"status": "checkpoint", "detail": tip + " Verify parity"})
    )
    monkeypatch.setattr("backlog_harness.engine.group_alive", lambda pid: False)
    monkeypatch.setattr(
        "backlog_harness.engine.branch_revision", lambda _: tip if same_branch else base
    )
    h.active[item.id] = SimpleNamespace(worker_stopped=False)
    result = asyncio.run(h.observe_restored_worker(item, folder.name, 99))
    if same_branch:
        assert result == Checkpoint(tip, "Verify parity")
    else:
        assert isinstance(result, CheckAssignment)


@pytest.mark.parametrize("pid", [0, 123])
def test_restart_consumes_retry_only_when_supervisor_registered(tmp_path, pid):
    from unittest.mock import AsyncMock, Mock

    from backlog_harness.dispatch_receipts import DispatchReceipts

    store = DispatchReceipts(tmp_path)
    item = Item("one", str(tmp_path.resolve()), "work/one")
    store.save_write(
        item.id,
        None,
        "original",
        "retry",
        {
            "assignment_retry": {"branch": item.branch, "worktree": item.worktree},
        },
    )
    h, access, launched, _, _ = make(receipts=store)
    h.stopping = True
    h.observe_restored_worker = AsyncMock()
    access.restore_workers = lambda: [("worker", item.id, item.worktree, item.branch, pid)]
    access.release_worker = Mock()

    asyncio.run(h.run())

    assert bool(store.saved_write(item.id)) == (pid == 0)
    assert not launched


@pytest.mark.parametrize("interruptions", range(16))
def test_named_recovery_has_a_finite_restart_safe_budget(tmp_path, interruptions):
    from backlog_harness.dispatch_receipts import MAX_RECOVERY_PASSES, DispatchReceipts

    assert MAX_RECOVERY_PASSES == 4
    event = ("unblock", "audit", "same")
    for index in range(MAX_RECOVERY_PASSES):
        store = DispatchReceipts(tmp_path)
        store.recover()
        event = ("unblock", "audit", "same" if index % 2 == 0 else "changed revision")
        store.clear_worker_retries("audit")
        assert store.start(event)
        assert not store.start(event)
        if not interruptions & (1 << index):
            store.finish(event, "The saved branch still needs repair")
    store = DispatchReceipts(tmp_path)
    store.recover()
    for evidence in ["same", "same", "new wording", "new version"] * 3:
        assert not store.start(("unblock", "audit", evidence))
    assert store.next_retry_delay([event]) is None
    assert store.start(("unblock", "other", "same"))
    assert store.recheck_parked("audit")
    assert not store.recheck_parked("audit")
    assert store.start(event)
    assert not store.start(event)


def test_checkpoint_handoff_validates_committed_evidence_and_deduplicates(tmp_path):
    import json
    import subprocess

    from backlog_harness.dispatch_receipts import DispatchReceipts
    from backlog_harness.engine import CheckAssignment, Checkpoint

    def git(*args):
        return subprocess.check_output(["git", "-C", str(tmp_path), *args], text=True).strip()

    git("init", "-b", "feature")
    git("config", "user.email", "test@example.invalid")
    git("config", "user.name", "Checkpoint test")
    git("commit", "--allow-empty", "-m", "base")
    base = git("rev-parse", "HEAD")
    (tmp_path / "proof.md").write_text("Occurrence 17 resolved after verified repair.")
    git("add", "proof.md")
    git("commit", "-m", "Verified fix")
    tip = git("rev-parse", "HEAD")
    receipts = DispatchReceipts(tmp_path)
    events = []
    harness = Harness(
        None, None, None, lambda name, **fields: events.append((name, fields)), receipts=receipts
    )
    item = Item("notifications", str(tmp_path), "feature")
    packet = {
        "completed": ["row 17 verified"],
        "remaining": ["row 41"],
        "evidence": ["proof.md"],
        "outcomes": [{"kind": "occurrence_resolved", "id": "17", "evidence": "proof.md"}],
    }
    for invalid in ["../outside", "uncommitted.txt", "proof*"]:
        assert isinstance(
            harness.accept_checkpoint(
                item,
                base,
                tip + " Check row 41",
                {**packet, "evidence": [invalid]},
                invocation="worker",
            ),
            CheckAssignment,
        )
    assert harness.accept_checkpoint(
        item, base, tip + " Check row 41", packet, invocation="worker"
    ) == Checkpoint(tip, "Check row 41", packet)
    saved = json.loads(receipts.finished(("checkpoint", item.id, tip)))
    assert (
        saved["handoff"] == packet
        and saved["invocation"] == "worker"
        and events[-1][1]["invocation"] == "worker"
    )
    assert isinstance(
        harness.accept_checkpoint(item, base, tip + " Check row 41", packet, invocation="worker"),
        CheckAssignment,
    )
    assert harness.accept_checkpoint(
        item, base, tip + " Check row 41", packet, invocation="worker", reattached=True
    ) == Checkpoint(tip, "Check row 41", packet)
    assert isinstance(
        harness.accept_checkpoint(
            item, base, tip + " Check row 41", packet, invocation="other", reattached=True
        ),
        CheckAssignment,
    )


def test_quota_deferral_keeps_the_current_handoff_and_recovery_allowance(tmp_path, monkeypatch):
    from backlog_harness.codex_circuit import CodexDeferred
    from backlog_harness.dispatch_receipts import DispatchReceipts
    from backlog_harness.engine import Checkpoint

    async def denied(*args, **kwargs):
        raise CodexDeferred("Codex usage limit cooldown is active")

    class Access:
        ready = denied
        unblock = denied

    async def scenario():
        receipts = DispatchReceipts(tmp_path)
        runner = Harness(Access(), denied, denied, lambda *args, **kw: None, receipts=receipts)
        ready = ("ready", "pilot", "original-revision")
        assert receipts.start(ready)
        await runner.prepare_item(ready, False)
        assert ready not in receipts.pending_handoffs()
        assert not receipts.stopped_assignment_checks()
        assert receipts.start(ready)

        unblock = ("unblock", "other", "blocked-revision")
        for _ in range(6):
            assert receipts.start(unblock)
            assert await runner.recover_evidence(unblock) is False
        assert receipts.start(unblock)

        merge = ("merge", "third", "worker-invocation")
        assert receipts.start(merge)
        await runner.integrate_evidence(merge)
        assert merge in receipts.pending_handoffs()

        revision = "a" * 40
        monkeypatch.setattr("backlog_harness.engine.branch_revision", lambda _: revision)
        item = Item("resuming", str(tmp_path), "resuming")
        checkpoint = Checkpoint(
            revision, "Verify the remaining change", {"completed": ["step one"]}
        )
        runner.dispatch(item, checkpoint)
        await runner.active[item.id].task
        runner.reap()
        assert runner.pending == [(item, checkpoint)]

    asyncio.run(scenario())


@pytest.mark.parametrize("legacy_state", [None, "pending", "finished"])
def test_interrupted_merge_resumes_once_without_losing_pending_delivery(tmp_path, legacy_state):
    import sqlite3
    from unittest.mock import AsyncMock

    from backlog_harness.dispatch_receipts import DispatchReceipts

    async def scenario():
        event = ("merge", "candidate", "accepted-v1")
        store = DispatchReceipts(tmp_path)
        assert store.start(event)
        if legacy_state:
            with sqlite3.connect(store.path) as db:
                db.execute("UPDATE receipts SET state='finished' WHERE action='merge'")
                db.execute(
                    "INSERT INTO receipts(action,item,evidence,state) VALUES(?,?,?,?)",
                    ("reconcile", "candidate", "Interrupted merge accepted-v1 ", legacy_state),
                )
        store.recover()
        store.recover()
        assert store.pending_handoffs() == [event]
        assert store.finished(event) is None
        observer = AsyncMock()
        observer.dispatch_events.return_value = []
        h, access, *_ = make(work_item_provider=observer, receipts=store)
        access.reconcile = AsyncMock()
        h.merge = AsyncMock(return_value=Agent(Outcome("success"), stopped=True))
        await h.cycle()
        await h.merge_job
        assert store.finished(event) == "success"
        store.recover()
        await h.cycle()
        h.merge.assert_awaited_once_with(target="candidate", evidence="accepted-v1")
        access.reconcile.assert_not_awaited()
        assert not store.pending_handoffs()

    asyncio.run(scenario())


@pytest.mark.parametrize("detail,legacy", [("success", True), ("failed", True), (None, False)])
def test_restart_preserves_completed_merge_outcomes_and_unrelated_receipts(
    tmp_path, detail, legacy
):
    import sqlite3

    from backlog_harness.dispatch_receipts import DispatchReceipts

    store = DispatchReceipts(tmp_path)
    event = ("merge", "candidate", "accepted-v1")
    assert store.start(event)
    with sqlite3.connect(store.path) as db:
        db.execute("UPDATE receipts SET state='finished',detail=? WHERE action='merge'", (detail,))
        if legacy:
            db.execute(
                "INSERT INTO receipts(action,item,evidence,state) VALUES(?,?,?,?)",
                ("reconcile", "candidate", "Interrupted merge accepted-v1 ", "finished"),
            )
    store.recover()
    assert not store.pending_handoffs()
    assert not store.start(event)


@pytest.mark.parametrize(
    "state", ["awaiting_acceptance", "completed", "accepted", "abandoned", "superseded"]
)
def test_recovered_merge_for_published_closed_item_needs_no_model(tmp_path, state):
    from unittest.mock import AsyncMock

    from backlog_harness.dispatch_receipts import DispatchReceipts

    async def scenario():
        store = DispatchReceipts(tmp_path)
        event = ("merge", "old-item", "saved-candidate")
        assert store.start(event)
        observer = AsyncMock()
        observer.item_status.return_value = state
        h, *_ = make(work_item_provider=observer, receipts=store)
        h.merge = AsyncMock()
        await h.integrate_evidence(event)
        observer.item_status.assert_awaited_once_with("old-item")
        h.merge.assert_not_awaited()
        assert store.finished(event) == f"Already {state}"
        store.recover()
        assert not store.pending_handoffs()

    asyncio.run(scenario())


def test_recovered_merge_retries_failed_status_read_then_integrates_once(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock

    from backlog_harness.dispatch_receipts import DispatchReceipts

    async def scenario():
        now = 1000
        monkeypatch.setattr("backlog_harness.dispatch_receipts.time.time", lambda: now)
        store = DispatchReceipts(tmp_path)
        event = ("merge", "old-item", "saved-candidate")
        assert store.start(event)
        observer = AsyncMock()
        observer.item_status.side_effect = [TimeoutError("status unavailable"), "awaiting_review"]
        observer.dispatch_events.return_value = []
        h, access, *_ = make(work_item_provider=observer, receipts=store, poll_interval=10)
        h.merge = AsyncMock(return_value=Agent(Outcome("success"), stopped=True))
        access.reconcile = AsyncMock()
        await h.integrate_evidence(event)
        h.merge.assert_not_awaited()
        assert store.finished(event) is None
        assert not store.pending_handoffs()
        assert store.next_retry_delay([event]) == 10
        store.recover()
        assert not store.pending_handoffs()
        assert not store.start(event)
        now += 10
        assert store.pending_handoffs() == [event]
        await h.cycle()
        await h.merge_job
        assert store.finished(event) == "success"
        await h.cycle()
        h.merge.assert_awaited_once_with(target="old-item", evidence="saved-candidate")
        access.reconcile.assert_not_awaited()
        assert not store.pending_handoffs()

    asyncio.run(scenario())


@pytest.mark.parametrize("fault", ["missing", "launch", "wait", "timeout"])
def test_unconfirmed_merge_keeps_delayed_ownership_across_restart(tmp_path, monkeypatch, fault):
    from unittest.mock import AsyncMock

    from backlog_harness.dispatch_receipts import DispatchReceipts

    async def scenario():
        now = 1000
        monkeypatch.setattr("backlog_harness.dispatch_receipts.time.time", lambda: now)
        store = DispatchReceipts(tmp_path)
        event = ("merge", "pilot", "saved-candidate")
        assert store.start(event)
        observer = AsyncMock()
        observer.item_status.return_value = "awaiting_review"
        observer.dispatch_events.return_value = []
        h, access, *_ = make(work_item_provider=observer, receipts=store, poll_interval=10)
        agent = Agent(None, stopped=True)
        if fault in {"wait", "timeout"}:
            agent.wait = AsyncMock(
                side_effect=TimeoutError() if fault == "timeout" else OSError("lost output")
            )
        h.merge = (
            AsyncMock(side_effect=OSError("launch unavailable"))
            if fault == "launch"
            else AsyncMock(return_value=agent)
        )
        access.reconcile = AsyncMock()
        await h.integrate_evidence(event)
        assert store.finished(event) is None
        assert not store.pending_handoffs()
        assert store.next_retry_delay([event]) == 10
        if fault != "launch":
            assert agent.killed
        store.recover()
        assert not store.pending_handoffs() and not store.start(event)
        now += 10
        assert store.pending_handoffs() == [event]
        h.merge = AsyncMock(return_value=Agent(Outcome("success"), stopped=True))
        await h.cycle()
        await h.merge_job
        assert store.finished(event) == "success"
        await h.cycle()
        h.merge.assert_awaited_once_with(target="pilot", evidence="saved-candidate")
        access.reconcile.assert_not_awaited()
        assert not store.pending_handoffs()

    asyncio.run(scenario())


@pytest.mark.parametrize(("poll", "delay"), [(0.04, 1.0), (10.0, 10.0)])
def test_failed_escalation_leaves_time_for_independent_work(tmp_path, monkeypatch, poll, delay):
    from types import SimpleNamespace

    from backlog_harness import dispatch_receipts

    class Unavailable(Access):
        async def escalate(self, item, reason):
            raise OSError("Decision service temporarily unavailable")

    now = 100.0
    monkeypatch.setattr(dispatch_receipts, "time", SimpleNamespace(time=lambda: now))
    store = dispatch_receipts.DispatchReceipts(tmp_path)
    event = ("unblock", "one", "failure")
    store.save_write(
        "one",
        None,
        "failure",
        "question",
        {"failed_assignment": Item("one", "/one", "one").__dict__, "reason": "failed"},
    )
    harness = Harness(
        Unavailable(), None, None, lambda *a, **kw: None, receipts=store, poll_interval=poll
    )
    assert store.start(event)
    assert not asyncio.run(harness.recover_evidence(event))
    now += delay - 0.01
    assert not store.start(event)
    assert store.start(("ready", "other", "revision"))
    now = 100.0 + delay
    assert store.start(event)
