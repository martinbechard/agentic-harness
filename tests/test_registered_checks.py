"""Registered workspace validation must not occupy the controller's dispatch lane."""

import asyncio
import threading
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from test_engine import make, settle

from backlog_harness.dispatch_receipts import DispatchReceipts
from backlog_harness.engine import Item, Outcome
from backlog_harness.work_item_provider import FileWorkItemProvider


def controller(tmp_path, **options):
    state = tmp_path / "state"
    state.mkdir()
    store = DispatchReceipts(state)
    event = ("ready", "saved", "v1")
    assert store.start(event)
    store.preparation_refused(event, "Preserve the registered workspace")
    workspace = tmp_path / "saved"
    workspace.mkdir()
    (workspace / "edits.bin").write_bytes(b"saved\x00\xff")
    record = {
        "binding": {"id": "saved", "worktree": str(workspace), "branch": "work/saved"},
        "payload": {
            "primary_locator": "backlog/ready/saved.md",
            "ready_revision": "v1",
            "checkpoint_path": "backlog/ready/saved.md",
            "checkpoint_tip": "a" * 40,
            "preserve_dirty_work": True,
            "preserve_outstanding_gates": True,
        },
    }
    provider = FileWorkItemProvider(
        str(tmp_path),
        ["backlog/ready"],
        "status-folders",
        ["observe"],
        recovery_command=["recover"],
    )
    provider.dispatch_events = AsyncMock(return_value=[event])
    provider.registered_assignment = AsyncMock(return_value=record)
    provider.item_status = AsyncMock(return_value="blocked")
    h, access, launched, _merged, events = make(
        receipts=store, work_item_provider=provider, **options
    )
    access.ready = AsyncMock(return_value=[Item("one", "/one", "one")])
    return h, access, launched, provider, store, event, record, events


@pytest.mark.parametrize("handoff", [None, "merge", "unblock"])
def test_slow_lookup_allows_independent_worker_and_full_capacity_handoffs(tmp_path, handoff):
    async def scenario():
        h, _access, launched, provider, _store, event, record, _ = controller(tmp_path, capacity=1)
        entered, release, handed = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def lookup(*_):
            entered.set()
            await release.wait()
            return record

        async def service(_):
            handed.set()

        provider.registered_assignment.side_effect = lookup
        h.integrate_evidence = service
        h.recover_evidence = service
        # The original failure offered the ordinary item first and the slow item second.
        provider.dispatch_events.return_value = [("ready", "one", "one-v1"), event]
        await asyncio.wait_for(h.cycle(), 1)
        await asyncio.wait_for(entered.wait(), 1)
        await asyncio.gather(*h.preparing.values())
        await asyncio.sleep(0)
        assert [row[0].id for row in launched] == ["one"]
        assert not release.is_set()
        for _ in range(3):
            await h.cycle()
        assert provider.registered_assignment.await_count == 1
        if handoff:
            provider.dispatch_events.return_value = [event, (handoff, "other", "due")]
            await asyncio.wait_for(h.cycle(), 1)
            await asyncio.wait_for(handed.wait(), 1)
            assert len(h.active) == h.capacity and not release.is_set()
        release.set()
        await asyncio.gather(*h.registered_checks.values())
        launched[0][2].finish(Outcome("blocked"))
        await settle(h)
        assert (Path(record["binding"]["worktree"]) / "edits.bin").read_bytes() == b"saved\x00\xff"

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "change", ["revision", "withdrawn", "owner", "workspace", "capacity", "pause"]
)
def test_completed_check_revalidates_offer_ownership_and_capacity(tmp_path, change):
    async def scenario():
        h, access, launched, provider, store, event, record, _ = controller(tmp_path)
        await h.cycle()
        await asyncio.gather(*h.registered_checks.values())
        if change == "revision":
            provider.dispatch_events.return_value = [("ready", "saved", "v2")]
            access.ready.return_value = []
        elif change == "withdrawn":
            provider.dispatch_events.return_value = []
        elif change == "owner":
            access.worker_ownership = lambda **query: "live" if query.get("item") else None
        elif change == "workspace":
            access.worker_ownership = lambda **query: "live" if query.get("workspace") else None
        elif change == "capacity":
            h.capacity = 1
            h.dispatch(Item("other", "/other", "work/other"))
            await asyncio.sleep(0)
        else:
            h.paused = True
        await h.cycle()
        await asyncio.sleep(0)
        assert not any(row[0].id == "saved" for row in launched)
        if change in {"revision", "withdrawn"}:
            assert store.registered_resume(event) is None
        if change == "owner":
            assert not h.registered_checks
        for row in launched:
            row[2].finish(Outcome("blocked"))
        await settle(h)
        await asyncio.gather(*h.preparing.values())
        assert (Path(record["binding"]["worktree"]) / "edits.bin").read_bytes() == b"saved\x00\xff"

    asyncio.run(scenario())


def test_changed_revision_cancels_pending_check_without_receipt_or_launch(tmp_path):
    async def scenario():
        h, _access, launched, provider, store, event, _record, _ = controller(tmp_path)
        entered, cancelled = asyncio.Event(), asyncio.Event()

        async def slow(*_):
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        provider.registered_assignment.side_effect = slow
        await h.cycle()
        await entered.wait()
        provider.dispatch_events.return_value = []
        await h.cycle()
        await asyncio.wait_for(cancelled.wait(), 1)
        await asyncio.gather(*h.registered_checks.values(), return_exceptions=True)
        await h.cycle()
        assert not launched and not h.registered_checks
        assert store.registered_resume(event) is None
        assert store.has_preparation_refusal(event)

    asyncio.run(scenario())


def test_timeout_reuses_git_check_keeps_heartbeat_and_retries_safely(tmp_path):
    async def scenario():
        h, _access, launched, provider, store, event, record, events = controller(
            tmp_path, provider_timeout=0.02, poll_interval=0.01, heartbeat_interval=0.005
        )
        entered, release = threading.Event(), threading.Event()
        calls = []

        def git_check(*args):
            calls.append(args)
            entered.set()
            assert release.wait(3)
            return True

        provider._registered_git_binding = git_check

        async def lookup(*_):
            await provider._check_registered_git("saved", "/saved", "branch", "tip", Path("item"))
            return record

        provider.registered_assignment.side_effect = lookup
        run = asyncio.create_task(h.run())
        try:
            for _ in range(200):
                if entered.is_set() and provider.registered_assignment.await_count >= 2:
                    break
                await asyncio.sleep(0.005)
            assert entered.is_set() and provider.registered_assignment.await_count >= 2
            assert len(calls) == 1 and not launched
            assert sum(name == "heartbeat" for name, _ in events) >= 2
            assert store.has_preparation_refusal(event)
            release.set()
            for _ in range(200):
                if launched:
                    break
                await asyncio.sleep(0.005)
            assert len(launched) == 1
            launched[0][2].finish(Outcome("blocked"))
            for _ in range(200):
                if not h.active:
                    break
                await asyncio.sleep(0.005)
            assert not h.active
        finally:
            release.set()
            h.complete = True
            h.wake.set()
            await asyncio.wait_for(run, 2)
        assert (Path(record["binding"]["worktree"]) / "edits.bin").read_bytes() == b"saved\x00\xff"

    asyncio.run(scenario())


def test_validation_tasks_are_bounded_and_shutdown_cancels_them(tmp_path):
    async def scenario():
        h, _access, launched, provider, store, _, _, _ = controller(tmp_path)
        offers = [("ready", f"saved-{n}", "v1") for n in range(20)]
        for event in offers:
            assert store.start(event)
            store.preparation_refused(event, "Preserve assignment")
        provider.dispatch_events.return_value = offers
        release = asyncio.Event()

        async def slow(*_):
            await release.wait()

        provider.registered_assignment.side_effect = slow
        await h.cycle()
        await asyncio.sleep(0)
        assert len(h.registered_checks) == 8
        for _ in range(3):
            await h.cycle()
        assert len(h.registered_checks) == provider.registered_assignment.await_count == 8
        tasks = list(h.registered_checks.values())
        h.complete = True
        await h.run()
        assert all(task.done() for task in tasks)
        assert not launched

    asyncio.run(scenario())


@pytest.mark.parametrize("withdraw", [False, True])
def test_file_observer_and_real_git_preserve_edits_during_background_validation(
    tmp_path, monkeypatch, withdraw
):
    import json
    import subprocess
    import sys

    def git(root, *args):
        return subprocess.check_output(["git", "-C", str(root), *args], text=True).strip()

    async def scenario():
        project, workspace = tmp_path / "project", tmp_path / "workspace"
        project.mkdir()
        git(project, "init", "-b", "main")
        git(project, "config", "user.email", "test@example.invalid")
        git(project, "config", "user.name", "Harness test")
        item = Path("backlog/ready/saved.md")
        (project / item).parent.mkdir(parents=True)
        (project / item).write_text("Status: Ready\nWork Item ID: saved\n")
        git(project, "add", str(item))
        git(project, "commit", "-m", "Ready")
        git(project, "worktree", "add", "-b", "work/saved", str(workspace))
        tip = git(workspace, "rev-parse", "HEAD")
        (workspace / item).write_text("Status: Running\nWork Item ID: saved\nUnpublished edits\n")
        dirty = workspace / "dirty.bin"
        dirty.write_bytes(b"preserve\x00\xff")
        h, _access, launched, _provider, store, event, _, events = controller(
            tmp_path, capacity=2, poll_interval=0.01, heartbeat_interval=0.01, provider_timeout=2
        )
        observation = {
            "state": "Ready",
            "dispatch_revision": "v1",
            "revision": "record-v1",
            "primary_locator": {"path": item.as_posix(), "revision": "record-v1"},
            "verified_assignment": {
                "branch": "work/saved",
                "path": item.as_posix(),
                "commit": tip,
                "worktree": str(workspace),
                "unpublished": True,
            },
            "reconciliation": {
                "facts": {
                    "state": "Ready",
                    "issue": None,
                    "diagnostics": [],
                    "question": None,
                }
            },
        }
        evidence = project / "observation.json"
        evidence.write_text(
            json.dumps(
                {
                    "events": [("ready", "one", "one-v1"), event],
                    "observation": observation,
                }
            )
        )
        observer = project / "observe.py"
        observer.write_text(
            "import json, sys\nfrom pathlib import Path\n"
            "request=json.load(sys.stdin)\ndata=json.loads(Path('observation.json').read_text())\n"
            "action=request['action']\n"
            "if action=='dispatch_events':\n"
            " value=[e for e in data['events'] if e[1] not in request['excluded']]\n"
            "elif action=='observe_recovery': value=data['observation']\n"
            "elif action=='item_status': value='blocked'\n"
            "else: raise AssertionError(action)\n"
            "print(json.dumps({action: value}))\n"
        )
        real = FileWorkItemProvider(
            str(project),
            ["backlog/ready"],
            "status-folders",
            [sys.executable, str(observer)],
            recovery_command=[sys.executable, str(observer)],
        )
        h.work_item_provider = real
        entered, release = threading.Event(), threading.Event()
        original = real._registered_git_binding
        checks = []

        def slow_git(*args):
            checks.append(args)
            entered.set()
            assert release.wait(5)
            return original(*args)

        monkeypatch.setattr(real, "_registered_git_binding", slow_git)
        run = asyncio.create_task(h.run())
        try:
            for _ in range(300):
                if entered.is_set() and launched:
                    break
                await asyncio.sleep(0.01)
            assert entered.is_set() and [row[0].id for row in launched] == ["one"]
            initial_observations = sum(name == "dispatch_observation" for name, _ in events)
            for _ in range(300):
                if sum(name == "dispatch_observation" for name, _ in events) > initial_observations:
                    break
                await asyncio.sleep(0.01)
            assert sum(name == "dispatch_observation" for name, _ in events) > initial_observations
            assert len(checks) == 1 and sum(name == "heartbeat" for name, _ in events) >= 2
            if withdraw:
                evidence.write_text(json.dumps({"events": [], "observation": observation}))
            release.set()
            for _ in range(300):
                if (withdraw and not h.registered_checks) or len(launched) == 2:
                    break
                await asyncio.sleep(0.01)
            assert [row[0].id for row in launched] == (["one"] if withdraw else ["one", "saved"])
            assert dirty.read_bytes() == b"preserve\x00\xff"
            assert (workspace / item).read_text().endswith("Unpublished edits\n")
        finally:
            release.set()
            for row in launched:
                row[2].finish(Outcome("blocked"))
            await settle(h)
            h.complete = True
            h.wake.set()
            await asyncio.wait_for(run, 2)
        assert git(workspace, "rev-parse", "HEAD") == tip
        if withdraw:
            assert store.registered_resume(event) is None

    asyncio.run(scenario())


def test_failed_check_waits_for_existing_poll_interval_before_retry(tmp_path):
    async def scenario():
        h, _access, launched, provider, store, event, _, _ = controller(tmp_path, poll_interval=60)
        provider.registered_assignment.side_effect = TimeoutError()
        await h.cycle()
        await asyncio.gather(*h.registered_checks.values())
        await h.cycle()
        await h.cycle()
        assert provider.registered_assignment.await_count == 1
        assert not h.registered_checks and not launched and store.has_preparation_refusal(event)

    asyncio.run(scenario())


def test_timed_out_git_threads_stay_bounded_and_completed_results_are_not_cached(tmp_path):
    async def scenario():
        provider = FileWorkItemProvider(str(tmp_path), [], "status-field", ["observe"])
        release = threading.Event()
        entered = set()
        calls = []

        def check(item, *_):
            entered.add(item)
            calls.append(item)
            assert release.wait(3)
            return True

        provider._registered_git_binding = check
        tasks = [
            asyncio.create_task(
                provider._check_registered_git(str(n), "/workspace", "branch", "tip", Path("item"))
            )
            for n in range(8)
        ]
        try:
            for _ in range(200):
                if len(entered) == 8:
                    break
                await asyncio.sleep(0.005)
            assert len(entered) == 8
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            assert len(provider._registered_git_tasks) == 8
            with pytest.raises(RuntimeError, match="at capacity"):
                await provider._check_registered_git(
                    "ninth", "/workspace", "branch", "tip", Path("item")
                )
        finally:
            release.set()
            await asyncio.gather(*provider._registered_git_tasks.values())
        # A completed result from a cancelled request is discarded, even for an identical key.
        assert await provider._check_registered_git(
            "0", "/workspace", "branch", "tip", Path("item")
        )
        assert calls.count("0") == 2 and not provider._registered_git_tasks

    asyncio.run(scenario())


def test_revision_churn_counts_cancelling_checks_until_provider_cleanup_finishes(tmp_path):
    async def scenario():
        h, _access, launched, provider, store, _, _, _ = controller(tmp_path)
        old = [("ready", f"old-{n}", "v1") for n in range(8)]
        new = [("ready", f"new-{n}", "v2") for n in range(8)]
        for event in [*old, *new]:
            assert store.start(event)
            store.preparation_refused(event, "Preserve assignment")
        cleanup, draining = asyncio.Event(), set()

        async def lookup(item, _):
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                draining.add(item)
                await cleanup.wait()
                raise

        provider.registered_assignment.side_effect = lookup
        provider.dispatch_events.return_value = old
        await h.cycle()
        for _ in range(10):
            await asyncio.sleep(0)
        assert provider.registered_assignment.await_count == 8
        provider.dispatch_events.return_value = new
        await h.cycle()
        for _ in range(10):
            await asyncio.sleep(0)
        assert len(draining) == 8
        for _ in range(3):
            await h.cycle()
        assert len(h.registered_checks) == 8
        assert provider.registered_assignment.await_count == 8
        cleanup.set()
        await asyncio.gather(*h.registered_checks.values(), return_exceptions=True)
        await h.cycle()
        assert set(h.registered_checks) == set(new)
        h.complete = True
        await h.run()
        assert not launched

    asyncio.run(scenario())


def test_new_writer_cancels_pending_check_and_releases_validation_slot(tmp_path):
    async def scenario():
        h, access, launched, provider, store, event, _, _ = controller(tmp_path)
        entered = asyncio.Event()

        async def lookup(*_):
            entered.set()
            await asyncio.Event().wait()

        provider.registered_assignment.side_effect = lookup
        await h.cycle()
        await entered.wait()
        access.worker_ownership = lambda **_: "live-owner"
        await h.cycle()
        await h.cycle()  # Repeated wakes must not interrupt cancellation cleanup.
        await asyncio.gather(*h.registered_checks.values(), return_exceptions=True)
        await h.cycle()
        assert not h.registered_checks and not launched
        assert store.has_preparation_refusal(event)

    asyncio.run(scenario())
