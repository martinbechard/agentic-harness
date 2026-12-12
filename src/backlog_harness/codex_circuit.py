"""Share Codex quota backoff across the roles and processes of one harness."""

import fcntl
import sqlite3
import time
from contextlib import closing
from pathlib import Path

QUOTA_EXIT = 75
RETRY_SECONDS = 30 * 60


class CodexUsageLimit(RuntimeError):
    """The Codex provider rejected a turn because the account reached its limit."""


class CodexDeferred(RuntimeError):
    """The circuit denied admission before creating an invocation."""


class CodexCircuit:
    def __init__(self, state, emit):
        state = Path(state)
        state.mkdir(parents=True, exist_ok=True)
        self.path = state / "codex-circuit.sqlite"
        self.probe_path = state / "codex-probe.lock"
        self.emit = emit
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS cooldown (id INTEGER PRIMARY KEY, retry_at REAL NOT NULL)"
            )

    def retry_at(self):
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute("SELECT retry_at FROM cooldown WHERE id=1").fetchone()
        return row[0] if row else None

    def delayed(self):
        due = self.retry_at()
        if due is None:
            return False
        if due > time.time():
            return True
        # A development or merge probe can outlast the cooldown it reserved.
        with self.probe_path.open("a") as lease:
            try:
                fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
        return False

    def admit(self):
        """Return a probe lease, or admit without a lease when the circuit is closed."""
        due = self.retry_at()
        if due is None:
            return None
        if due > time.time():
            raise CodexDeferred("Codex usage limit cooldown is active")
        lease = self.probe_path.open("a")
        try:
            try:
                fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise CodexDeferred("A Codex recovery probe is in progress") from None
            # Another process may have finished its probe just before we got the lock.
            due = self.retry_at()
            if due is None:
                lease.close()
                return None
            if due > time.time():
                raise CodexDeferred("Codex usage limit cooldown is active")
            self._cooldown(probe=True)
            self.emit("codex_circuit_probe_started")
            return lease
        except BaseException:
            lease.close()
            raise

    def _cooldown(self, *, probe=False):
        retry_at = time.time() + RETRY_SECONDS
        with closing(sqlite3.connect(self.path)) as db, db:
            if probe:
                db.execute("UPDATE cooldown SET retry_at=? WHERE id=1", (retry_at,))
                return retry_at
            if db.execute("INSERT OR IGNORE INTO cooldown VALUES (1,?)", (retry_at,)).rowcount:
                return retry_at
        return None

    def finish(self, lease, exit_code):
        if lease is not None:
            with lease:
                if exit_code == 0:
                    with closing(sqlite3.connect(self.path)) as db, db:
                        db.execute("DELETE FROM cooldown WHERE id=1")
                    self.emit("codex_circuit_closed")
                else:
                    retry_at = self._cooldown(probe=True)
                    self.emit("codex_circuit_probe_failed", level="ERROR", retry_at=retry_at)
        elif exit_code == QUOTA_EXIT:
            retry_at = self._cooldown()
            if retry_at is not None:
                self.emit(
                    "codex_circuit_opened",
                    level="ERROR",
                    reason="usageLimitExceeded",
                    retry_at=retry_at,
                )
