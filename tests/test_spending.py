"""Spending leases stop real subprocesses without losing saved work."""

import asyncio
import hashlib
import json
import os
import sys
import time

import pytest

from backlog_harness.engine import Item
from backlog_harness.process import Agents, Process
from backlog_harness.spending import SpendingDeferred, SpendingGate


def gate(tmp_path, **deadlines):
    path = tmp_path / "spending.json"
    path.write_text(
        json.dumps(
            {
                "version": 2,
                "repository": str(tmp_path),
                "items": {
                    key: {"allow_until": value, "issued_at": time.time(), "approval_id": "approval"}
                    for key, value in deadlines.items()
                },
            }
        )
    )
    return SpendingGate(path, tmp_path, tmp_path / "state")


@pytest.mark.parametrize("deadline", [0, -1, True, None, "later", float("nan"), float("inf")])
def test_invalid_or_expired_authorization_is_held(tmp_path, deadline):
    assert gate(tmp_path, item=deadline).held("item")


def test_identity_missing_corrupt_and_overlong_reports_fail_closed(tmp_path):
    check = gate(tmp_path, item=time.time() + 20)
    check.check("item")
    assert check.held(None) and check.held("other")
    check.path.write_text("{")
    assert check.held("item")
    check.path.write_text("x" * 262145)
    assert check.held("item")
    check.path.write_text(json.dumps({"version": 2, "repository": "/foreign", "items": {}}))
    assert check.held("item")
    check.path.unlink()
    assert check.held("item")
    assert gate(tmp_path, item=time.time() + 60).held("item")


def test_legacy_or_missing_approval_never_authorizes_paid_work(tmp_path):
    check = gate(tmp_path, item=time.time() + 20)
    value = json.loads(check.path.read_text())
    value["version"] = 1
    check.path.write_text(json.dumps(value))
    assert check.held("item")
    value["version"] = 2
    del value["items"]["item"]["approval_id"]
    check.path.write_text(json.dumps(value))
    assert check.held("item")


def test_paid_codex_roles_require_gate_and_durable_admissions(tmp_path):
    command = [sys.executable, "-m", "backlog_harness.codex"]
    config = {"project": str(tmp_path), "state": str(tmp_path / "state"), "access": command}
    with pytest.raises(ValueError, match="item-budget spending gate"):
        Agents(config, lambda *_args, **_fields: None)
    check = gate(tmp_path, item=time.time() + 20)
    config.update(spending_gate=str(check.path), spending_admissions=False)
    with pytest.raises(ValueError, match="durable admissions"):
        Agents(config, lambda *_args, **_fields: None)


def test_denied_launch_creates_no_invocation(tmp_path):
    async def scenario():
        with pytest.raises(SpendingDeferred):
            await Process.start(
                [sys.executable, "-c", "raise AssertionError('launched')"],
                {"role": "access", "target_item": "item"},
                tmp_path,
                tmp_path / "state",
                lambda *a, **kw: None,
                spending=gate(tmp_path),
            )
        assert not (tmp_path / "state").exists()

    asyncio.run(scenario())


def test_silent_process_stops_without_response_wait_and_other_item_continues(tmp_path):
    async def scenario():
        check = gate(tmp_path, first=time.time() + 20, second=time.time() + 20)

        async def start(item):
            return await Process.start(
                [sys.executable, "-c", "import time; time.sleep(60)"],
                {"role": "access", "target_item": item},
                tmp_path,
                tmp_path / "state",
                lambda *a, **kw: None,
                spending=check,
            )

        first, second = await start("first"), await start("second")
        try:
            gate(tmp_path, second=time.time() + 20)
            await asyncio.wait_for(first.process.wait(), 3)
            with pytest.raises(SpendingDeferred):
                await first.response()
            assert first.result.parent.exists()
            assert second.process.returncode is None
        finally:
            await first.kill()
            await second.kill()

    asyncio.run(scenario())


def test_expiry_kills_process_group(tmp_path):
    async def scenario():
        check = gate(tmp_path, item=time.time() + 0.5)
        code = "import subprocess,sys,time; subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)']); time.sleep(60)"
        agent = await Process.start(
            [sys.executable, "-c", code],
            {"role": "access", "target_item": "item"},
            tmp_path,
            tmp_path / "state",
            lambda *a, **kw: None,
            spending=check,
        )
        try:
            with pytest.raises(SpendingDeferred):
                await asyncio.wait_for(agent.response(), 4)
            for _ in range(50):
                try:
                    os.killpg(agent.process.pid, 0)
                except ProcessLookupError:
                    break
                await asyncio.sleep(0.02)
            else:
                pytest.fail("Invocation descendants survived spending stop")
        finally:
            await agent.kill()

    asyncio.run(scenario())


def test_restored_identity_mismatch_persists_global_hold(tmp_path):
    check = gate(tmp_path)
    config = {
        "project": str(tmp_path),
        "state": str(tmp_path / "state"),
        "spending_gate": str(check.path),
    }
    agents = Agents(config, lambda *a, **kw: None)
    agents.worker_ownership = lambda **kw: ("different", "item", str(tmp_path), "branch", 123)
    with pytest.raises(RuntimeError, match="ownership"):
        agents.stop_restored_spending(Item("item", str(tmp_path), "branch"), "original", 123)
    gate(tmp_path, item=time.time() + 20, other=time.time() + 20)
    assert Agents(config, lambda *a, **kw: None).spending_held("other")


def test_restored_supervisor_stops_and_preserves_assignment(tmp_path):
    async def scenario():
        check = gate(tmp_path)
        item = Item("item", str(tmp_path), "branch")
        agents = Agents(
            {
                "project": str(tmp_path),
                "state": str(tmp_path / "state"),
                "spending_gate": str(check.path),
            },
            lambda *a, **kw: None,
        )
        agent = await Process.start(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            {
                "role": "development",
                "item": {"id": item.id, "worktree": item.worktree, "branch": item.branch},
            },
            tmp_path,
            tmp_path / "state",
            lambda *a, **kw: None,
            development_timeout=60,
        )
        try:
            for _ in range(100):
                owner = agents.worker_ownership(item=item.id)
                if owner and owner[-1] == agent.process.pid:
                    break
                await asyncio.sleep(0.01)
            assert agents.stop_restored_spending(item, agent.id, agent.process.pid)
            await asyncio.wait_for(agent.process.wait(), 3)
            assert agents.worker_ownership(item=item.id) is not None
            assert agent.result.with_name("request.json").exists()
        finally:
            await agent.kill()

    asyncio.run(scenario())


def test_revocation_during_launch_is_rechecked(tmp_path):
    async def scenario():
        class Revoked:
            path = tmp_path / "unused-gate.json"
            project = str(tmp_path)
            calls = 0

            def admit(self, item, invocation, folder):
                return None

            def check(self, item, **kwargs):
                self.calls += 1
                if self.calls > 1:
                    raise SpendingDeferred("Revoked during launch")

        events = []
        with pytest.raises(SpendingDeferred):
            await Process.start(
                [sys.executable, "-c", "import time; time.sleep(60)"],
                {"role": "access", "target_item": "item"},
                tmp_path,
                tmp_path / "state",
                lambda name, **fields: events.append(name),
                spending=Revoked(),
            )
        assert "agent_group_stopped" in events
        assert "agent_exited" in events

    asyncio.run(scenario())


def test_scheduler_preserves_held_checkpoint_and_runs_other_pending_item():
    from test_engine import make

    from backlog_harness.engine import Checkpoint

    async def scenario():
        harness, access, launched, _, _ = make()
        access.items = []
        access.spending_held = lambda item: item == "held"
        checkpoint = Checkpoint("a" * 40, "Continue preserved work", {})
        held = Item("held", "/held", "held")
        harness.pending = [(held, checkpoint), (Item("allowed", "/allowed", "allowed"), False)]
        try:
            await harness.cycle()
            await asyncio.sleep(0)
            assert harness.pending == [(held, checkpoint)]
            assert [entry[0].id for entry in launched] == ["allowed"]
        finally:
            tasks = [attempt.task for attempt in harness.active.values()]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    asyncio.run(scenario())


def test_configuration_requires_named_dispatch_and_resolves_gate_path(tmp_path):
    from backlog_harness.cli import load_config

    config = {
        "project": str(tmp_path),
        "state": "state",
        "spending_gate": "budget.json",
        "evidence_dispatch": True,
        "work_item_provider": {"type": "file", "command": [sys.executable, "observer.py"]},
        **{role: [sys.executable, "agent.py"] for role in ("access", "development", "merge")},
    }
    path = tmp_path / "config.json"
    path.write_text(json.dumps(config))
    assert load_config(path)["spending_gate"] == str(tmp_path / "budget.json")
    config["evidence_dispatch"] = False
    path.write_text(json.dumps(config))
    with pytest.raises(ValueError, match="named evidence dispatch"):
        load_config(path)


def test_invalid_future_publication_never_becomes_valid(tmp_path, monkeypatch):
    check = gate(tmp_path)
    check.path.write_text(
        json.dumps(
            {
                "version": 2,
                "repository": str(tmp_path),
                "items": {
                    "item": {"issued_at": 100, "allow_until": 160, "approval_id": "approval"}
                },
            }
        )
    )
    for now in (100, 131, 159):
        monkeypatch.setattr("backlog_harness.spending.time.time", lambda now=now: now)
        assert check.held("item")


def test_controller_crash_does_not_disable_spending_stop(tmp_path):
    import subprocess

    check = gate(tmp_path, item=time.time() + 2)
    script = tmp_path / "controller.py"
    script.write_text("""
import asyncio,os,sys
from pathlib import Path
from backlog_harness.process import Process
from backlog_harness.spending import SpendingGate
async def main():
    root=Path(sys.argv[1])
    agent=await Process.start([sys.executable,'-c','import time; time.sleep(60)'],
        {'role':'development','item':{'id':'item','worktree':str(root),'branch':'branch'}},
        root,root/'state',lambda *a,**kw:None,development_timeout=60,
        spending=SpendingGate(root/'spending.json',root,root/'state'))
    print(agent.process.pid,flush=True)
    await asyncio.sleep(.4)
    os._exit(0)
asyncio.run(main())
""")
    controller = subprocess.run(
        [sys.executable, str(script), str(tmp_path)],
        capture_output=True,
        text=True,
        check=True,
        timeout=5,
    )
    group = int(controller.stdout.strip())
    try:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                os.killpg(group, 0)
            except ProcessLookupError:
                break
            time.sleep(0.05)
        else:
            pytest.fail("Worker survived controller loss and lease expiry")
        assert list((tmp_path / "state").glob("*/spending-stop"))
        assert list((tmp_path / "state").glob("*/request.json"))
        assert check.held("item")
    finally:
        try:
            os.killpg(group, 9)
        except ProcessLookupError:
            pass


def test_admission_is_durable_before_backend_and_blocks_unmeasured_retry(tmp_path):
    async def scenario():
        check = gate(tmp_path, item=time.time() + 20)
        check.require_admission = True

        def authorize(covered):
            value = json.loads(check.path.read_text())
            value["items"]["item"].update(
                window_id="reviewed-window", bootstrap_allowed=True, covered_invocations=covered
            )
            check.path.write_text(json.dumps(value))

        authorize([])
        code = (
            "import json,os,pathlib,time; p=pathlib.Path(os.environ['HARNESS_REQUEST']); "
            "a=p.parent.parent.parent/'spending-admissions'/(p.parent.name+'.json'); "
            "assert json.loads(a.read_text())['invocation_id']==p.parent.name; time.sleep(60)"
        )
        first = await Process.start(
            [sys.executable, "-c", code],
            {"role": "access", "target_item": "item"},
            tmp_path,
            tmp_path / "state",
            lambda *a, **kw: None,
            spending=check,
        )
        try:
            receipt = json.loads((check.admissions / (first.id + ".json")).read_text())
            assert receipt["folder"] == str(first.result.parent)
            assert receipt["bootstrap_deadline"] - receipt["admitted_at"] == 25
            await asyncio.sleep(0.1)
            assert first.process.returncode is None
            with pytest.raises(SpendingDeferred, match="earlier invocation"):
                await Process.start(
                    [sys.executable, "-c", "raise AssertionError('must not start')"],
                    {"role": "access", "target_item": "item"},
                    tmp_path,
                    tmp_path / "state",
                    lambda *a, **kw: None,
                    spending=check,
                )
            assert len(list(check.admissions.glob("*.json"))) == 1
            authorize([first.id])
            second = await Process.start(
                [sys.executable, "-c", "import time; time.sleep(60)"],
                {"role": "access", "target_item": "item"},
                tmp_path,
                tmp_path / "state",
                lambda *a, **kw: None,
                spending=check,
            )
            await second.kill()
            assert len(list(check.admissions.glob("*.json"))) == 2
            assert json.loads((check.admissions / (first.id + ".json")).read_text()) == receipt
        finally:
            await first.kill()

    asyncio.run(scenario())


def test_spending_supervisor_preserves_submission_lock_in_surviving_backend(tmp_path):
    import signal

    from backlog_harness.human_submission import SubmissionBusy, ownership

    async def scenario():
        check = gate(tmp_path, item=time.time() + 20)
        job = tmp_path / "submission"
        marker = tmp_path / "backend.pid"
        with ownership(job) as descriptor:
            agent = await Process.start(
                [
                    sys.executable,
                    "-c",
                    (
                        "import pathlib,subprocess,sys; "
                        f"child=subprocess.Popen([sys.executable,'-c','import os,time; os.fstat({descriptor}); time.sleep(60)'],"
                        f"start_new_session=True,pass_fds=({descriptor},)); "
                        "pathlib.Path('backend.pid').write_text(str(child.pid))"
                    ),
                ],
                {"role": "access", "target_item": "item"},
                tmp_path,
                tmp_path / "state",
                lambda *a, **kw: None,
                spending=check,
                ownership_fd=descriptor,
            )
            for _ in range(100):
                if marker.exists():
                    break
                await asyncio.sleep(0.01)
            assert marker.exists()
            backend_pid = int(marker.read_text())
            for _ in range(100):
                if agent.process.returncode is not None:
                    break
                await asyncio.sleep(0.01)
            assert agent.process.returncode == 0
            os.kill(backend_pid, 0)
        try:
            with pytest.raises(SubmissionBusy), ownership(job):
                pass
        finally:
            os.kill(backend_pid, signal.SIGKILL)
            await agent.kill()
        for _ in range(100):
            try:
                with ownership(job):
                    return
            except SubmissionBusy:
                await asyncio.sleep(0.01)
        pytest.fail("Submission lock remained held after backend cleanup")

    asyncio.run(scenario())


def test_spending_supervisor_records_confirmed_prebackend_exec_refusal(tmp_path):
    async def scenario():
        agent = await Process.start(
            [str(tmp_path / "missing-backend")],
            {"role": "access", "target_item": "item"},
            tmp_path,
            tmp_path / "state",
            lambda *a, **kw: None,
            spending=gate(tmp_path, item=time.time() + 20),
        )
        with pytest.raises(SpendingDeferred):
            await agent.response()
        assert (agent.result.parent / "backend-not-started").exists()
        assert not agent.result.exists()
        await agent.kill()

    asyncio.run(scenario())


def test_spending_watchdog_records_confirmed_refusal_before_readiness(tmp_path, monkeypatch):
    from backlog_harness import spending_worker

    class RefusingGate:
        def __init__(self, *args):
            pass

        def check(self, *args, **kwargs):
            raise SpendingDeferred("authorization changed before watchdog readiness")

    stopped = []
    monkeypatch.setattr(spending_worker, "SpendingGate", RefusingGate)
    monkeypatch.setattr(
        spending_worker, "stop", lambda group, folder, reason: stopped.append(reason)
    )

    spending_worker.watch(
        [
            "123",
            "spending.json",
            str(tmp_path),
            str(tmp_path / "state"),
            "item",
            str(tmp_path),
            "window",
        ]
    )

    assert (
        tmp_path / "backend-not-started"
    ).read_text() == "authorization changed before watchdog readiness"
    assert stopped == ["authorization changed before watchdog readiness"]
    assert not (tmp_path / "spending-watch-ready").exists()


def test_spending_watchdog_records_confirmed_readiness_write_refusal(tmp_path, monkeypatch):
    from backlog_harness import spending_worker

    class AcceptingGate:
        def __init__(self, *args):
            pass

        def check(self, *args, **kwargs):
            pass

    original_write_text = spending_worker.Path.write_text

    def write_text(path, *args, **kwargs):
        if path.name == "spending-watch-ready.pending":
            raise OSError("readiness unavailable")
        return original_write_text(path, *args, **kwargs)

    stopped = []
    monkeypatch.setattr(spending_worker, "SpendingGate", AcceptingGate)
    monkeypatch.setattr(spending_worker.Path, "write_text", write_text)
    monkeypatch.setattr(
        spending_worker, "stop", lambda group, folder, reason: stopped.append(reason)
    )

    spending_worker.watch(
        [
            "123",
            "spending.json",
            str(tmp_path),
            str(tmp_path / "state"),
            "item",
            str(tmp_path),
            "window",
        ]
    )

    assert (tmp_path / "backend-not-started").read_text() == "readiness unavailable"
    assert stopped == ["readiness unavailable"]
    assert not (tmp_path / "spending-watch-ready").exists()


def test_spending_watchdog_does_not_certify_refusal_after_readiness_is_visible(
    tmp_path, monkeypatch
):
    from backlog_harness import spending_worker

    class AcceptingGate:
        def __init__(self, *args):
            pass

        def check(self, *args, **kwargs):
            pass

    original_replace = spending_worker.os.replace

    def replace_then_fail(source, destination):
        original_replace(source, destination)
        raise OSError("publication outcome uncertain")

    stopped = []
    monkeypatch.setattr(spending_worker, "SpendingGate", AcceptingGate)
    monkeypatch.setattr(spending_worker.os, "replace", replace_then_fail)
    monkeypatch.setattr(
        spending_worker, "stop", lambda group, folder, reason: stopped.append(reason)
    )

    spending_worker.watch(
        [
            "123",
            "spending.json",
            str(tmp_path),
            str(tmp_path / "state"),
            "item",
            str(tmp_path),
            "window",
        ]
    )

    assert (tmp_path / "spending-watch-ready").read_text() == "ready"
    assert not (tmp_path / "backend-not-started").exists()
    assert stopped == ["publication outcome uncertain"]


def test_spending_supervisor_records_confirmed_watchdog_launch_refusal(tmp_path, monkeypatch):
    from backlog_harness import spending_worker

    class AcceptingGate:
        def __init__(self, *args):
            pass

        def check(self, *args, **kwargs):
            pass

    stopped = []
    monkeypatch.setattr(spending_worker, "SpendingGate", AcceptingGate)
    monkeypatch.setattr(
        spending_worker.subprocess,
        "Popen",
        lambda *args, **kwargs: (_ for _ in ()).throw(OSError("watchdog unavailable")),
    )
    monkeypatch.setattr(
        spending_worker, "stop", lambda group, folder, reason: stopped.append(reason)
    )

    result = spending_worker.supervise(
        [
            "spending.json",
            str(tmp_path),
            str(tmp_path / "state"),
            "item",
            str(tmp_path),
            "window",
            "backend",
        ]
    )

    assert result == 1
    assert (tmp_path / "backend-not-started").read_text() == "watchdog unavailable"
    assert stopped == ["watchdog unavailable"]
    assert not (tmp_path / "spending-watch-ready").exists()


def test_admission_requires_reviewed_window_and_does_not_launch_on_corruption(tmp_path):
    async def scenario():
        check = gate(tmp_path, item=time.time() + 20)
        check.require_admission = True

        async def start():
            return await Process.start(
                [sys.executable, "-c", "raise AssertionError('must not start')"],
                {"role": "access", "item": {"id": "item"}},
                tmp_path,
                tmp_path / "state",
                lambda *a, **kw: None,
                spending=check,
            )

        with pytest.raises(SpendingDeferred, match="reviewed launch"):
            await start()
        value = json.loads(check.path.read_text())
        value["items"]["item"].update(
            window_id="window", bootstrap_allowed=True, covered_invocations=[]
        )
        check.path.write_text(json.dumps(value))
        (check.admissions / "broken.json").write_text("null")
        with pytest.raises(SpendingDeferred, match="Invalid retained"):
            await start()

    asyncio.run(scenario())


def test_changing_window_stops_existing_backend_without_waiting_for_parent_poll(tmp_path):
    async def scenario():
        check = gate(tmp_path, item=time.time() + 20)
        check.require_admission = True
        value = json.loads(check.path.read_text())
        value["items"]["item"].update(
            window_id="first", bootstrap_allowed=True, covered_invocations=[]
        )
        check.path.write_text(json.dumps(value))
        agent = await Process.start(
            [
                sys.executable,
                "-c",
                "import os,pathlib,time; pathlib.Path(os.environ['HARNESS_RESULT']).write_text('{}'); time.sleep(60)",
            ],
            {"role": "access", "target_item": "item"},
            tmp_path,
            tmp_path / "state",
            lambda *a, **kw: None,
            spending=check,
        )
        try:
            for _ in range(100):
                if agent.result.exists():
                    break
                await asyncio.sleep(0.01)
            assert agent.result.exists()
            value["items"]["item"]["window_id"] = "second"
            check.path.write_text(json.dumps(value))
            await asyncio.wait_for(agent.process.wait(), 0.8)
            assert (agent.result.parent / "spending-stop").exists()
            assert "window changed" in (agent.result.parent / "spending-stop").read_text()
        finally:
            await agent.kill()

    asyncio.run(scenario())


def test_changing_approval_stops_existing_backend(tmp_path):
    async def scenario():
        check = gate(tmp_path, item=time.time() + 20)
        check.require_admission = True
        value = json.loads(check.path.read_text())
        value["items"]["item"].update(
            window_id="window", bootstrap_allowed=True, covered_invocations=[]
        )
        check.path.write_text(json.dumps(value))
        agent = await Process.start(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            {"role": "access", "target_item": "item"},
            tmp_path,
            tmp_path / "state",
            lambda *a, **kw: None,
            spending=check,
        )
        try:
            assert agent.admission_approval == "approval"
            value["items"]["item"]["approval_id"] = "new-approval"
            check.path.write_text(json.dumps(value))
            await asyncio.wait_for(agent.process.wait(), 0.8)
            for _ in range(50):
                if agent.spending_stop or (agent.result.parent / "spending-stop").exists():
                    break
                await asyncio.sleep(0.01)
            reason = agent.spending_stop or (agent.result.parent / "spending-stop").read_text()
            assert "approval changed" in reason
        finally:
            await agent.kill()

    asyncio.run(scenario())


def test_restart_rejects_receipt_with_removed_window_identity(tmp_path):
    check = gate(tmp_path, item=time.time() + 20)
    check.require_admission = True
    value = json.loads(check.path.read_text())
    value["items"]["item"].update(
        window_id="window", bootstrap_allowed=True, covered_invocations=[]
    )
    check.path.write_text(json.dumps(value))
    first = "a" * 32
    folder = tmp_path / "state" / first
    folder.mkdir(parents=True)
    (folder / "request.json").write_text("{}")
    check.admit("item", first, folder)
    path = check.admissions / (first + ".json")
    receipt = json.loads(path.read_text())
    del receipt["window_id"]
    path.write_text(json.dumps(receipt))
    restarted = SpendingGate(check.path, tmp_path, tmp_path / "state", require_admission=True)
    second = "b" * 32
    folder = tmp_path / "state" / second
    folder.mkdir()
    (folder / "request.json").write_text("{}")
    with pytest.raises(SpendingDeferred, match="Invalid retained admission"):
        restarted.admit("item", second, folder)


def test_admission_warning_drains_current_call_and_blocks_next(tmp_path):
    async def scenario():
        check = gate(tmp_path, item=time.time() + 20)
        check.require_admission = True
        policy = json.loads(check.path.read_text())
        policy["items"]["item"].update(
            window_id="window", bootstrap_allowed=True, covered_invocations=[]
        )
        check.path.write_text(json.dumps(policy))
        code = "import os,pathlib,time;time.sleep(.3);pathlib.Path(os.environ['HARNESS_RESULT']).write_text('{\"complete\":true}')"
        first = await Process.start(
            [sys.executable, "-c", code],
            {"role": "access", "target_item": "item"},
            tmp_path,
            tmp_path / "state",
            lambda *a, **kw: None,
            spending=check,
            admission_only_timeout=3,
        )
        gate(tmp_path)
        assert await asyncio.wait_for(first.response(), 4) == {"complete": True}
        assert first.result.exists()
        with pytest.raises(SpendingDeferred):
            await Process.start(
                [sys.executable, "-c", "raise AssertionError('must not launch')"],
                {"role": "access", "target_item": "item"},
                tmp_path,
                tmp_path / "state",
                lambda *a, **kw: None,
                spending=check,
                admission_only_timeout=3,
            )

    asyncio.run(scenario())


def test_admission_only_deadline_survives_controller_loss(tmp_path):
    import subprocess

    check = gate(tmp_path, item=time.time() + 20)
    policy = json.loads(check.path.read_text())
    policy["items"]["item"].update(
        window_id="window", bootstrap_allowed=True, covered_invocations=[]
    )
    check.path.write_text(json.dumps(policy))
    script = tmp_path / "controller.py"
    script.write_text("""
import asyncio,os,sys
from pathlib import Path
from backlog_harness.process import Process
from backlog_harness.spending import SpendingGate
async def main():
 root=Path(sys.argv[1])
 agent=await Process.start([sys.executable,'-c','import time;time.sleep(60)'],
  {'role':'merge','target_item':'item'},root,root/'state',lambda *a,**kw:None,
  spending=SpendingGate(root/'spending.json',root,root/'state',require_admission=True),admission_only_timeout=.7)
 print(agent.process.pid,flush=True)
 await asyncio.sleep(.2)
 os._exit(0)
asyncio.run(main())
""")
    controller = subprocess.run(
        [sys.executable, str(script), str(tmp_path)],
        capture_output=True,
        text=True,
        check=True,
        timeout=5,
    )
    group = int(controller.stdout.strip())
    try:
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            groups = subprocess.run(
                ["ps", "-axo", "pgid="], capture_output=True, text=True, check=True
            ).stdout.split()
            if str(group) not in groups:
                break
            time.sleep(0.05)
        else:
            pytest.fail("Admitted call survived its deadline after controller loss")
        (marker,) = list((tmp_path / "state").glob("*/spending-stop"))
        assert "execution timeout" in marker.read_text()
        assert not check.held("item")  # Deadline, not expired spending permission, terminated it.
    finally:
        try:
            os.killpg(group, 9)
        except (ProcessLookupError, PermissionError):
            pass


def test_admission_only_rejects_unrecorded_launch(tmp_path):
    async def scenario():
        with pytest.raises(ValueError, match="durable spending admission"):
            await Process.start(
                [sys.executable, "-c", "raise AssertionError('launched')"],
                {"role": "access", "target_item": "item"},
                tmp_path,
                tmp_path / "state",
                lambda *a, **kw: None,
                spending=gate(tmp_path, item=time.time() + 20),
                admission_only_timeout=1,
            )
        assert not (tmp_path / "state").exists()

    asyncio.run(scenario())


@pytest.mark.parametrize("access,decision", [(120, 300), (300, 120)])
def test_guardian_uses_action_specific_timeout(tmp_path, access, decision):
    agents = Agents(
        {
            "state": str(tmp_path),
            "access_timeout": access,
            "decision_timeout": decision,
            "work_item_provider": {"type": "file"},
        },
        lambda *a, **kw: None,
    )
    assert agents.invocation_timeout("access", {"action": "decision"}) == decision
    assert agents.invocation_timeout("access", {"action": "reconcile", "target_item": "item"}) == 60
    assert agents.invocation_timeout("access", {"action": "ready", "target_item": "item"}) == min(
        access, 300
    )


def test_direct_item_budget_hold_drains_current_backend_and_refuses_next(tmp_path):
    async def scenario():
        check = SpendingGate(
            tmp_path / "unused-lease.json",
            tmp_path,
            tmp_path / "state",
            require_admission=True,
            durable_budget=True,
        )
        relative = "backlog/item.md"
        canonical = tmp_path / relative
        canonical.parent.mkdir()
        canonical.write_bytes(b"approved item")
        row = {
            "item_id": "item",
            "window_id": "window",
            "approval_id": "approval",
            "canonical_path": relative,
            "canonical_revision": hashlib.sha256(
                relative.encode() + b"\0" + canonical.read_bytes()
            ).hexdigest(),
            "covered_receipts": [],
            "cost_usd": 1,
            "hold": None,
            "observed_at": time.time(),
            "budget": {
                "status": "approved",
                "approval_id": "approval",
                "cap_usd": 5,
                "spent_usd": 1,
                "telemetry_coverage": "complete",
                "admission_allowed": True,
            },
        }
        ledger = {
            "repository": str(tmp_path),
            "items": {"item": "current"},
            "windows": {"current": row},
        }
        check.ledger.write_text(json.dumps(ledger))
        request = {"role": "access", "target_item": "item"}
        command = [sys.executable, "-c", "import time; time.sleep(.5)"]
        agent = await Process.start(
            command,
            request,
            tmp_path,
            check.state,
            lambda *a, **kw: None,
            spending=check,
            admission_only_timeout=5,
        )
        try:
            row["budget"].update(admission_allowed=False, reason="cap_exhausted")
            check.ledger.write_text(json.dumps(ledger))
            with pytest.raises(SpendingDeferred, match="cap_exhausted"):
                await Process.start(
                    command,
                    request,
                    tmp_path,
                    check.state,
                    lambda *a, **kw: None,
                    spending=check,
                    admission_only_timeout=5,
                )
            assert await asyncio.wait_for(agent.process.wait(), 3) == 0
            assert not (agent.result.parent / "spending-stop").exists()
            assert not check.path.exists()
        finally:
            await agent.kill()

    asyncio.run(scenario())
