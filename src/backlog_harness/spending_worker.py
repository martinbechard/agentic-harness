"""Keep spending enforcement alive when the controller disappears."""

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

# This executable is launched from its pinned release, including in an uninstalled checkout.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from backlog_harness.spending import SpendingDeferred, SpendingGate
from backlog_harness.worker_owner import group_alive


def stop(group, folder, reason):
    try:
        (folder / "spending-stop").write_text(reason[:4000])
    finally:
        try:
            os.killpg(group, signal.SIGKILL)
        except ProcessLookupError:
            pass


def refuse_before_backend(group, folder, reason):
    """Record proof that no backend started before stopping the invocation group."""
    try:
        (folder / "backend-not-started").write_text(str(reason)[:4000])
    finally:
        stop(group, folder, str(reason))


def watch(arguments):
    group, path, project, state, item, directory, window, *tail = arguments
    approval = tail.pop(0) if tail and not tail[0].replace(".", "", 1).isdigit() else None
    deadline = tail
    group, folder = int(group), Path(directory)
    gate = SpendingGate(path, project, state)
    ready_path = folder / "spending-watch-ready"
    ready = False
    try:
        if not deadline:
            gate.check(item, window_id=window or None, approval_id=approval)
        staged_ready = folder / "spending-watch-ready.pending"
        staged_ready.write_text("ready")
        os.replace(staged_ready, ready_path)
        ready = True
        while group_alive(group):
            if deadline:
                if time.monotonic() >= float(deadline[0]):
                    raise TimeoutError("Admitted invocation exceeded its execution timeout")
            else:
                gate.check(item, window_id=window or None, approval_id=approval)
            time.sleep(0.2)
    except BaseException as exc:  # noqa: BLE001 - watchdog failure must stop spending
        if ready or ready_path.exists():
            stop(group, folder, str(exc))
        else:
            refuse_before_backend(group, folder, exc)


def supervise(arguments):
    execution_deadline = None
    if arguments[:1] == ["--admission-only"]:
        execution_deadline = time.monotonic() + float(arguments[1])
        arguments = arguments[2:]
    pass_fds = []
    while arguments[:1] == ["--pass-fd"]:
        pass_fds.append(int(arguments[1]))
        arguments = arguments[2:]
    approval = None
    if arguments[:1] == ["--approval-id"]:
        approval = arguments[1]
        arguments = arguments[2:]
    path, project, state, item, directory, window, *command = arguments
    folder = Path(directory)
    group = os.getpgrp()
    try:
        if execution_deadline is None:
            SpendingGate(path, project, state).check(
                item, window_id=window or None, approval_id=approval
            )
    except SpendingDeferred as exc:
        refuse_before_backend(group, folder, exc)
        return 1
    try:
        guardian = subprocess.Popen(
            [
                sys.executable,
                __file__,
                "--watch",
                str(group),
                path,
                project,
                state,
                item,
                directory,
                window,
                *([approval] if approval else []),
                *([str(execution_deadline)] if execution_deadline is not None else []),
            ],
            start_new_session=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError as exc:
        refuse_before_backend(group, folder, exc)
        return 1
    deadline = time.monotonic() + 5
    while not (folder / "spending-watch-ready").exists():
        if guardian.poll() is not None or time.monotonic() >= deadline:
            guardian.terminate()
            guardian.wait()
            refuse_before_backend(group, folder, "Independent spending watchdog did not start")
            return 1
        time.sleep(0.01)
    # The guardian remains until this whole invocation group has gone, including
    # descendants left after a backend exits. It is not owned by the controller.
    try:
        child = subprocess.Popen(command, pass_fds=tuple(pass_fds))
    except OSError as exc:
        refuse_before_backend(group, folder, exc)
        return 1
    while child.poll() is None:
        if guardian.poll() is not None:
            stop(group, folder, "Independent spending watchdog exited")
        try:
            return child.wait(timeout=0.2)
        except subprocess.TimeoutExpired:
            pass
    return child.returncode


if __name__ == "__main__":
    if sys.argv[1:2] == ["--watch"]:
        watch(sys.argv[2:])
    else:
        sys.exit(supervise(sys.argv[1:]))
