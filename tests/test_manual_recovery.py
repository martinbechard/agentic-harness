"""Root owns diagnosis; failure signals must never dispatch paid recovery."""

import asyncio
import json
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from backlog_harness.dispatch_receipts import DispatchReceipts
from backlog_harness.engine import CheckAssignment, Harness, Item, Outcome


def make(tmp_path, events=()):
    receipts = DispatchReceipts(tmp_path)
    access = SimpleNamespace(
        failure=AsyncMock(),
        status=AsyncMock(),
        escalate=AsyncMock(),
        reconcile=AsyncMock(),
        unblock=AsyncMock(),
    )
    provider = SimpleNamespace(dispatch_events=AsyncMock(return_value=list(events)))
    emitted = []
    harness = Harness(
        access,
        AsyncMock(),
        AsyncMock(),
        lambda event, **kw: emitted.append((event, kw)),
        receipts=receipts,
        work_item_provider=provider,
        manual_recovery=True,
    )
    return harness, receipts, access, emitted


def test_failure_and_unknown_outcome_never_ask_recovery_agents(tmp_path):
    harness, _, access, _ = make(tmp_path)
    item = Item("item", str(tmp_path), "work/item")

    async def scenario():
        assert isinstance(await harness.failed(item, "failed", transient=True), CheckAssignment)
        assert isinstance(await harness.stopped_without_result(item, "unknown"), CheckAssignment)

    asyncio.run(scenario())
    for method in [access.failure, access.status, access.escalate]:
        method.assert_not_awaited()


def test_recovery_events_notify_once_and_healthy_item_still_prepares(tmp_path):
    async def scenario():
        events = [
            ("reconcile", "broken", "invocation"),
            ("unblock", "blocked", "revision"),
            ("ready", "healthy", "new"),
        ]
        harness, receipts, access, emitted = make(tmp_path, events)
        harness.prepare_item = AsyncMock()
        await harness.evidence_cycle()
        await asyncio.gather(*harness.preparing.values())
        assert harness.prepare_item.await_args.args[0] == events[-1]
        await harness.evidence_cycle()
        assert len([e for e, _ in emitted if e == "recovery_required"]) == 2
        assert {row[1] for row in receipts.manual_interventions()} == {"broken", "blocked"}
        access.reconcile.assert_not_awaited()
        access.unblock.assert_not_awaited()
        receipts.recover(manual_recovery=True)
        restarted, _, again, _ = make(tmp_path, events[:2])
        await restarted.evidence_cycle()
        again.reconcile.assert_not_awaited()
        again.unblock.assert_not_awaited()

    asyncio.run(scenario())


@pytest.mark.parametrize("action", ["ready", "merge", "epic_check"])
def test_interrupted_preparation_or_merge_stays_manual_after_restart(tmp_path, action):
    _, receipts, _, _ = make(tmp_path)
    event = (action, "item", "evidence")
    receipts.start(event)
    receipts.recover(manual_recovery=True)
    receipts.recover(manual_recovery=True)
    assert [row[:3] for row in receipts.manual_interventions()] == [event]
    assert not receipts.start(event)


def test_failed_merge_is_not_automatically_retried(tmp_path):
    async def scenario():
        harness, receipts, _, _ = make(tmp_path)
        event = ("merge", "item", "candidate")
        receipts.start(event)
        agent = SimpleNamespace(
            wait=AsyncMock(return_value=Outcome("failed", detail="inspect")), kill=AsyncMock()
        )
        harness.merge = AsyncMock(return_value=agent)
        await harness.integrate_evidence(event)
        receipts.recover(manual_recovery=True)
        assert receipts.manual_interventions()[0][:3] == event
        assert not receipts.start(event)
        harness.merge.assert_awaited_once()

    asyncio.run(scenario())


def test_denied_developer_is_not_requeued_on_allowance_renewal(tmp_path, monkeypatch):
    from backlog_harness.spending import SpendingDeferred

    async def scenario():
        harness, receipts, _, _ = make(tmp_path)
        item = Item("item", str(tmp_path), "work/item")
        event = ("ready", "item", "revision")
        receipts.start(event)
        receipts.assigned(event, item)
        harness.assigned_revisions[item.id] = "revision"
        monkeypatch.setattr("backlog_harness.engine.branch_revision", lambda _: "a" * 40)
        harness.launch = AsyncMock(side_effect=SpendingDeferred("Review cost before continuing"))
        harness.dispatch(item)
        await harness.active["item"].task
        harness.reap()
        assert not harness.pending
        assert receipts.manual_interventions()[0][:3] == event
        harness.launch = AsyncMock()
        harness.work_item_provider.dispatch_events.return_value = [event]
        await harness.evidence_cycle()
        harness.launch.assert_not_awaited()

    asyncio.run(scenario())


def test_stopped_workspace_and_failed_epic_never_restart_automatically(tmp_path):
    async def scenario():
        events = [("ready", "stopped", "revision"), ("epic_check", "epic", "revision")]
        harness, receipts, access, _ = make(tmp_path, events)
        item = Item("stopped", str(tmp_path), "work/stopped")
        receipts.start(events[0])
        receipts.assigned(events[0], item)
        receipts.stopped("stopped")
        access.epic_complete = AsyncMock(side_effect=RuntimeError("Epic check failed"))
        await harness.evidence_cycle()
        await harness.evidence_cycle()
        harness.launch.assert_not_awaited()
        access.epic_complete.assert_awaited_once()
        assert {row[1] for row in receipts.manual_interventions()} == {"stopped", "epic"}

    asyncio.run(scenario())


def test_prepared_budget_hold_survives_fresh_accounting_until_review(tmp_path):
    async def scenario():
        harness, receipts, access, emitted = make(tmp_path)
        item = Item("item", str(tmp_path), "work/item")
        event = ("ready", item.id, "revision")
        receipts.start(event)
        receipts.assigned(event, item)
        harness.assigned_revisions[item.id] = event[2]
        harness.pending.append((item, False))
        harness.pending_ready_offers[item.id] = (event, False, None)
        held = True
        access.spending_held = lambda key: held
        access.item_budget_hold_reason = lambda key: (
            "Budget held for item: Accounting observation is stale"
        )
        dispatched = []
        harness.dispatch = lambda item, interrupted: dispatched.append(item)
        await harness.cycle()
        assert receipts.manual_interventions() == [
            (*event, access.item_budget_hold_reason(item.id))
        ]
        assert [name for name, _ in emitted].count("recovery_required") == 1
        held = False
        await harness.cycle()
        assert not dispatched and harness.pending == [(item, False)]
        assert receipts.recheck_budget_hold(item.id)
        await harness.cycle()
        assert receipts.assigned_revision(item, item.worktree) == event[2]
        assert dispatched == [item]
        assert not receipts.manual_interventions()

    asyncio.run(scenario())


def test_operator_rechecks_only_reviewed_native_prepare_and_new_offer_runs_once(
    tmp_path, monkeypatch, capsys
):
    from backlog_harness import cli

    harness, receipts, _, _ = make(tmp_path)
    old = ("ready", "item", "old-revision")
    new = ("ready", "item", "new-revision")
    budget = ("ready", "budget-item", "budget-revision")
    unrelated = ("merge", "other-item", "unrelated-revision")
    reason = "File provider lacked permission for the lock"
    budget_reason = "Budget held for budget-item: Accounting observation is stale"
    for event, why in ((old, reason), (budget, budget_reason), (unrelated, reason)):
        assert receipts.start(event)
        if event[0] == "ready":
            receipts.mark_ready_preparation(event, native=True)
        receipts.manual_intervention(event, why)
    assert not receipts.recheck_native_preparation("item", new[2], reason)
    assert not receipts.recheck_native_preparation("wrong-item", old[2], reason)
    assert not receipts.recheck_native_preparation("item", old[2], "wrong reason")
    assert not receipts.recheck_native_preparation(unrelated[1], unrelated[2], reason)
    assert not receipts.recheck_native_preparation(budget[1], budget[2], budget_reason)

    monkeypatch.setattr(
        cli, "load_config", lambda _: {"state": str(tmp_path), "evidence_dispatch": True}
    )
    argv = [
        "backlog-harness",
        "--config",
        "unused",
        "--recheck-recovery",
        old[1],
        "--recheck-revision",
        old[2],
    ]
    monkeypatch.setattr(sys, "argv", argv)
    with pytest.raises(SystemExit) as missing_reason:
        cli.main()
    assert missing_reason.value.code == 2
    monkeypatch.setattr(sys, "argv", [*argv, "--recheck-reason", reason])
    cli.main()
    assert json.loads(capsys.readouterr().out) == {"item": old[1], "rearmed": True}
    cli.main()
    assert json.loads(capsys.readouterr().out) == {"item": old[1], "rearmed": False}
    assert set(receipts.manual_interventions()) == {(*budget, budget_reason), (*unrelated, reason)}

    async def scenario():
        harness.prepare_item = AsyncMock()
        await harness.evidence_cycle()
        harness.prepare_item.assert_not_awaited()
        harness.work_item_provider.dispatch_events.return_value = [new, budget, unrelated]
        await harness.evidence_cycle()
        await asyncio.gather(*harness.preparing.values())
        harness.preparing.clear()
        await harness.evidence_cycle()
        harness.prepare_item.assert_awaited_once()
        assert harness.prepare_item.await_args.args[0] == new

    asyncio.run(scenario())
