"""Keep one writer per item and workspace across controller loss."""

import asyncio
import os
import runpy
import signal
import sqlite3
import subprocess
import sys
import time

import pytest

from backlog_harness import worker_owner
from backlog_harness.engine import Item
from backlog_harness.process import Agents, Process
from backlog_harness.worker_owner import AssignmentOccupied, WorkerOwners, group_alive, supervise


def reserve(tmp_path):
    owners = WorkerOwners(tmp_path)
    item = Item("one", str(tmp_path), "work/one")
    owners.reserve("attempt", item.__dict__)
    (tmp_path / "attempt").mkdir()
    (tmp_path / "attempt/request.json").write_text("{}")
    return owners


def test_restart_cancels_a_launch_that_has_not_claimed_its_assignment(tmp_path, monkeypatch):
    owners = reserve(tmp_path)
    with pytest.raises(AssignmentOccupied):
        owners.reserve("other", Item("another", str(tmp_path), "work/other").__dict__)
    assert owners.restore() == [("attempt", "one", str(tmp_path.resolve()), "work/one", 0)]
    monkeypatch.setattr(os, "getpgrp", os.getpid)
    assert supervise(owners.path, "attempt", os.getpid(), 1, ["/never-start-this"]) == 1
    assert not group_alive(0)
    owners.forget("attempt")
    assert not owners.restore()


def test_owner_query_is_read_only_and_matches_item_or_workspace(tmp_path):
    owners = reserve(tmp_path)
    before = owners.restore()

    assert owners.ownership(item="one") == before[0]
    assert owners.ownership(workspace=str(tmp_path)) == before[0]
    assert owners.ownership(item="other") is None
    assert owners.restore() == before


def test_launcher_requires_an_isolated_group(tmp_path, monkeypatch):
    owners = reserve(tmp_path)
    monkeypatch.setattr(os, "getpgrp", lambda: -1)
    with pytest.raises(RuntimeError, match="own process group"):
        supervise(owners.path, "attempt", os.getpid(), 1, ["/never-start-this"])


@pytest.mark.parametrize("orphaned", [False, True])
def test_supervisor_records_actual_exit_before_cleaning_up(tmp_path, monkeypatch, orphaned):
    owners = reserve(tmp_path)
    pid = os.getpid()
    parent = os.getppid()
    monkeypatch.setattr(os, "getpgrp", os.getpid)
    stops = []
    monkeypatch.setattr(os, "killpg", lambda group, sig: stops.append((group, sig)))
    args = [
        worker_owner.__file__,
        str(owners.path),
        "attempt",
        str(-1 if orphaned else parent),
        "2",
        sys.executable,
        "-c",
        "raise SystemExit(7)",
    ]
    monkeypatch.setattr(sys, "argv", args)
    with pytest.raises(SystemExit) as stopped:
        runpy.run_path(worker_owner.__file__, run_name="__main__")
    assert stopped.value.code == 7
    assert (tmp_path / "attempt/worker-exit").read_text() == "7"
    assert stops == ([(pid, signal.SIGKILL)] if orphaned else [])


def test_supervisor_enforces_original_deadline(tmp_path, monkeypatch):
    owners = reserve(tmp_path)
    monkeypatch.setattr(os, "getpgrp", os.getpid)
    stops = []
    monkeypatch.setattr(os, "killpg", lambda group, sig: stops.append((group, sig)))
    with pytest.raises(subprocess.TimeoutExpired):
        supervise(
            owners.path,
            "attempt",
            os.getppid(),
            0.15,
            [sys.executable, "-c", "import time; time.sleep(60)"],
        )
    assert stops == [(os.getpid(), signal.SIGKILL)]


def test_real_timeout_stops_descendants_even_without_controller(tmp_path):
    owners = reserve(tmp_path)
    child = tmp_path / "child"
    backend = (
        "from pathlib import Path; import subprocess,sys,time; "
        "p=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)']); "
        "Path(sys.argv[1]).write_text(str(p.pid)); time.sleep(60)"
    )
    supervisor = subprocess.Popen(
        [
            sys.executable,
            worker_owner.__file__,
            str(owners.path),
            "attempt",
            "-1",
            "1",
            sys.executable,
            "-c",
            backend,
            str(child),
        ],
        start_new_session=True,
    )
    try:
        assert supervisor.wait(timeout=6) == -signal.SIGKILL
        assert child.is_file()
        limit = time.monotonic() + 2
        while group_alive(supervisor.pid) and time.monotonic() < limit:
            time.sleep(0.02)
        assert not group_alive(supervisor.pid)
    finally:
        if supervisor.poll() is None:
            os.killpg(supervisor.pid, signal.SIGKILL)
            supervisor.wait()


def test_failed_process_creation_releases_its_reserved_workspace(tmp_path, monkeypatch):
    async def fail(*_args, **_kwargs):
        raise OSError("spawn failed")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fail)
    item = Item("one", str(tmp_path), "work/one")
    with pytest.raises(OSError, match="spawn failed"):
        asyncio.run(
            Process.start(
                ["test"],
                {"role": "development", "item": item.__dict__},
                tmp_path,
                tmp_path,
                lambda *_args, **_fields: None,
                development_timeout=1,
            )
        )
    assert not [path for path in tmp_path.iterdir() if path.is_dir()]
    assert not list(tmp_path.glob("*/request.json"))
    assert not WorkerOwners(tmp_path).restore()
    with pytest.raises(OSError, match="spawn failed"):
        asyncio.run(
            Process.start(
                ["test"], {"role": "access"}, tmp_path, tmp_path, lambda *_args, **_fields: None
            )
        )


def test_process_does_not_spawn_when_final_worker_reservation_loses_race(tmp_path, monkeypatch):
    item = Item("one", str(tmp_path), "work/one")
    WorkerOwners(tmp_path).reserve("winner", item.__dict__)
    spawned = False

    async def spawn(*_args, **_kwargs):
        nonlocal spawned
        spawned = True
        raise AssertionError("A losing reservation must not create a process")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    with pytest.raises(AssignmentOccupied):
        asyncio.run(
            Process.start(
                ["never"],
                {"role": "development", "item": item.__dict__},
                tmp_path,
                tmp_path,
                lambda *_args, **_fields: None,
                development_timeout=1,
            )
        )
    assert not spawned
    assert not [path for path in tmp_path.iterdir() if path.is_dir()]
    assert not list(tmp_path.glob("*/request.json"))


@pytest.mark.parametrize(
    ("code", "result", "success"),
    [
        (None, '{"status":"success"}', False),
        ("0", "broken", False),
        ("1", '{"status":"success"}', False),
        ("0", '{"status":"blocked"}', False),
        ("0", '{"status":"success"}', True),
    ],
)
def test_only_a_confirmed_success_requests_integration(tmp_path, code, result, success):
    folder = tmp_path / "attempt"
    folder.mkdir()
    (folder / "result.json").write_text(result)
    if code is not None:
        (folder / "worker-exit").write_text(code)
    agents = Agents({"state": str(tmp_path)}, lambda *_args, **_fields: None)
    assert agents.restored_delivery_succeeded("attempt") is success


@pytest.mark.parametrize("connected", [False, True])
def test_progress_survives_live_stream_disconnect(tmp_path, monkeypatch, connected):
    import io
    from types import SimpleNamespace

    class Disconnected(io.BytesIO):
        def write(self, value):
            raise BrokenPipeError("controller exited")

    stream = io.BytesIO() if connected else Disconnected()
    monkeypatch.setattr(worker_owner.sys, "stdout", SimpleNamespace(buffer=stream))
    (tmp_path / "request.json").write_text("{}")
    data = b"original progress\n" * 400
    source = tmp_path / "backend-output"
    source.write_bytes(data)
    worker_owner.forward_output(source.open("rb"), tmp_path)
    if connected:
        assert stream.getvalue() == data
        assert not (tmp_path / "output.log").exists()
    else:
        assert (tmp_path / "output.log").read_bytes() == data


def test_latest_delivery_survives_release_and_old_cleanup_cannot_replace_new_attempt(tmp_path):
    owners = reserve(tmp_path)
    agents = Agents({"state": str(tmp_path)}, lambda *_args, **_kwargs: None)
    folder = tmp_path / "attempt"
    (folder / "worker-exit").write_text("0")
    (folder / "result.json").write_text('{"status":"success"}')
    finished = (folder / "worker-exit").stat().st_mtime

    def latest():
        with sqlite3.connect(owners.path) as db:
            return db.execute("SELECT item,status,finished FROM development_results").fetchall()

    agents.release_worker("attempt")
    assert latest() == [("one", "success", finished)]
    assert owners.restore() == []
    owners.reserve("replacement", Item("one", str(tmp_path), "work/one").__dict__)
    agents.release_worker("attempt")
    assert latest() == [("one", None, None)]
    assert owners.restore()[0][0] == "replacement"
