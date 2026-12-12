"""Bind each development process group to its assignment across controller restarts."""

import fcntl
import os
import signal
import sqlite3
import subprocess
import sys
import threading
from contextlib import closing
from pathlib import Path

from backlog_harness.log_storage import OUTPUT_LIMIT, append_bounded


class AssignmentOccupied(Exception):
    """Another reservation already owns the item or workspace."""


class WorkerOwners:
    def __init__(self, state):
        self.path = Path(state) / "worker-owners.sqlite3"
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS workers (invocation TEXT PRIMARY KEY, "
                "item TEXT NOT NULL UNIQUE, workspace TEXT NOT NULL UNIQUE, branch TEXT NOT NULL, "
                "pid INTEGER)"
            )

            db.execute(
                "CREATE TABLE IF NOT EXISTS development_results "
                "(item TEXT PRIMARY KEY, status TEXT, finished REAL)"
            )

    def reserve(self, invocation, item):
        with closing(sqlite3.connect(self.path)) as db, db:
            try:
                db.execute(
                    "INSERT INTO workers(invocation,item,workspace,branch) VALUES(?,?,?,?)",
                    (
                        invocation,
                        item["id"],
                        str(Path(item["worktree"]).resolve()),
                        item["branch"],
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise AssignmentOccupied("The item or workspace is already reserved") from exc

            db.execute(
                "INSERT OR REPLACE INTO development_results VALUES(?,NULL,NULL)", (item["id"],)
            )

    def restore(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            # A late child of the old controller must lose the right to start its backend.
            db.execute("UPDATE workers SET pid=0 WHERE pid IS NULL")
            return db.execute("SELECT invocation,item,workspace,branch,pid FROM workers").fetchall()

    def ownership(self, *, item=None, workspace=None):
        """Read the current owner without reserving, restoring, or changing it."""
        if (item is None) == (workspace is None):
            raise ValueError("Query ownership by exactly one item or workspace")
        field = "item" if item is not None else "workspace"
        value = item if item is not None else str(Path(workspace).resolve())
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute(
                f"SELECT invocation,item,workspace,branch,pid FROM workers WHERE {field}=?",
                (value,),
            ).fetchone()

    def forget(self, invocation, status=None, finished=None):
        with closing(sqlite3.connect(self.path)) as db, db:
            # Release ownership and retain its handoff together, including pre-upgrade workers.
            db.execute(
                "INSERT OR REPLACE INTO development_results "
                "SELECT item,?,? FROM workers WHERE invocation=?",
                (status, finished, invocation),
            )
            db.execute("DELETE FROM workers WHERE invocation=?", (invocation,))


def group_alive(pid):
    if pid:
        try:
            os.killpg(pid, 0)
            return True
        except ProcessLookupError:
            pass
    return False


def forward_output(source, folder):
    # The backend always writes to its supervisor. Losing the controller only
    # disconnects the live stream, even if the backend logs after the restart.
    connected = True
    with source, (folder / "request.json").open("rb") as request:
        fcntl.flock(request, fcntl.LOCK_SH)
        while chunk := os.read(source.fileno(), 4096):
            if connected:
                try:
                    sys.stdout.buffer.write(chunk)
                    sys.stdout.buffer.flush()
                    continue
                except BrokenPipeError:
                    connected = False
            append_bounded(folder / "output.log", chunk, OUTPUT_LIMIT)


def supervise(database, invocation, controller_pid, timeout, command):
    pid = os.getpid()
    if os.getpgrp() != pid:
        raise RuntimeError("Development supervisor requires its own process group")
    with closing(sqlite3.connect(database)) as db, db:
        if not db.execute(
            "UPDATE workers SET pid=? WHERE invocation=? AND pid IS NULL", (pid, invocation)
        ).rowcount:
            return 1
    folder = Path(database).parent / invocation
    try:
        process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        output = threading.Thread(target=forward_output, args=(process.stdout, folder), daemon=True)
        output.start()
        try:
            exit_code = process.wait(timeout)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
            os.killpg(pid, signal.SIGKILL)
            raise
        # A descendant can inherit stdout after the backend exits. Group cleanup
        # must still proceed if that descendant never closes its end of the pipe.
        output.join(timeout=1)
        # Persist the backend exit before disposing of an orphaned process group.
        temporary = folder / "worker-exit.tmp"
        temporary.write_text(str(exit_code))
        temporary.replace(folder / "worker-exit")
        return exit_code
    finally:
        # With no controller left to reap descendants, this group cleans up itself.
        if os.getppid() != controller_pid:
            os.killpg(pid, signal.SIGKILL)


if __name__ == "__main__":
    raise SystemExit(
        supervise(sys.argv[1], sys.argv[2], int(sys.argv[3]), float(sys.argv[4]), sys.argv[5:])
    )
