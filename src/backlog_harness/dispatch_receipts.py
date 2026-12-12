"""Persist item-specific evidence across polls and controller restarts."""

import json
import sqlite3
import time
from contextlib import closing
from pathlib import Path

# Charge a pass before external I/O, including replay of an uncertain publication.
MAX_RECOVERY_PASSES = 4


NATIVE_PREPARATION = "provider-native preparation"


class DispatchReceipts:
    @classmethod
    def for_named_recovery(cls, state, evidence_dispatch):
        directory = Path(state) if evidence_dispatch else Path(state) / "blocked-recovery"
        directory.mkdir(parents=True, exist_ok=True)
        return cls(directory)

    def __init__(self, state):
        self.path = Path(state) / "dispatch-receipts.sqlite3"
        with closing(sqlite3.connect(self.path)) as db, db:
            # Decision submissions and the runner can open the same new database.
            # Serialize the schema check and migration as one transaction.
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "CREATE TABLE IF NOT EXISTS receipts (action TEXT, item TEXT, evidence TEXT, "
                "state TEXT NOT NULL, detail TEXT, PRIMARY KEY(action,item,evidence))"
            )
            if "recheck_after" not in {r[1] for r in db.execute("PRAGMA table_info(receipts)")}:
                db.execute("ALTER TABLE receipts ADD COLUMN recheck_after REAL")

            if "skip_reason" not in {r[1] for r in db.execute("PRAGMA table_info(receipts)")}:
                db.execute("ALTER TABLE receipts ADD COLUMN skip_reason TEXT")

            db.execute(
                "CREATE TABLE IF NOT EXISTS recovery_attempts (item TEXT PRIMARY KEY, "
                "attempts INTEGER NOT NULL, error_reported INTEGER NOT NULL DEFAULT 0)"
            )

            if "worker_retries" not in {
                row[1] for row in db.execute("PRAGMA table_info(recovery_attempts)")
            }:
                db.execute(
                    "ALTER TABLE recovery_attempts ADD COLUMN worker_retries INTEGER NOT NULL DEFAULT 0"
                )

            if "passes" not in {
                row[1] for row in db.execute("PRAGMA table_info(recovery_attempts)")
            }:
                db.execute(
                    "ALTER TABLE recovery_attempts ADD COLUMN passes INTEGER NOT NULL DEFAULT 0"
                )
            db.execute(
                "CREATE TABLE IF NOT EXISTS latest_unblock (item TEXT PRIMARY KEY, finished REAL NOT NULL, "
                "detail TEXT NOT NULL, retry_at REAL, failed INTEGER NOT NULL)"
            )

            db.execute(
                "CREATE TABLE IF NOT EXISTS unblock_failures (item TEXT PRIMARY KEY, finished REAL NOT NULL, "
                "detail TEXT NOT NULL)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS reconciliation_watch (item TEXT PRIMARY KEY, value TEXT NOT NULL)"
            )
            db.execute("CREATE TABLE IF NOT EXISTS tracker_outages (operation TEXT PRIMARY KEY)")

            db.execute(
                "CREATE TABLE IF NOT EXISTS recovery_writes (item TEXT PRIMARY KEY, "
                "epic TEXT, evidence TEXT NOT NULL, operation TEXT NOT NULL, payload TEXT NOT NULL)"
            )

            db.execute(
                "CREATE TABLE IF NOT EXISTS recovered_ready (item TEXT PRIMARY KEY, epic TEXT, "
                "revision TEXT NOT NULL, refusal TEXT)"
            )

            db.execute(
                "CREATE TABLE IF NOT EXISTS registered_resumes (item TEXT PRIMARY KEY, "
                "revision TEXT NOT NULL, binding TEXT NOT NULL, payload TEXT NOT NULL)"
            )

    def reconciliation_watches(self):
        with closing(sqlite3.connect(self.path)) as db:
            return {
                item: json.loads(value)
                for item, value in db.execute("SELECT item,value FROM reconciliation_watch")
            }

    def watch_reconciliation(self, item, watch):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(
                "INSERT OR REPLACE INTO reconciliation_watch VALUES(?,?)", (item, json.dumps(watch))
            )

    def ready_handoffs(self, epic=None):
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute(
                "SELECT item,revision,refusal FROM recovered_ready WHERE ? IS NULL OR epic=? "
                "ORDER BY rowid",
                (epic, epic),
            ).fetchall()

    def prepare_handoff(self, item, revision, reason):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(
                "UPDATE recovered_ready SET refusal=? WHERE item=? AND revision=?",
                (reason, item, revision),
            )

    def clear_handoff(self, item):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("DELETE FROM recovered_ready WHERE item=?", (item,))

    def ready_handoff(self, item, epic, revision):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(
                "INSERT OR REPLACE INTO recovered_ready VALUES(?,?,?,NULL)", (item, epic, revision)
            )

    def save_write(self, item, epic, evidence, operation, payload):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(
                "INSERT INTO recovery_writes VALUES(?,?,?,?,?)",
                (item, epic, evidence, operation, json.dumps(payload)),
            )

    def saved_write(self, item):
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute(
                "SELECT operation,payload FROM recovery_writes WHERE item=?", (item,)
            ).fetchone()
            return (row[0], json.loads(row[1])) if row else None

    def replace_write(self, item, operation, payload):
        with closing(sqlite3.connect(self.path)) as db, db:
            changed = db.execute(
                "UPDATE recovery_writes SET payload=? WHERE item=? AND operation=?",
                (json.dumps(payload), item, operation),
            )
            if not changed.rowcount:
                raise ValueError("Recovery write changed before retry")

    def retry_unchanged_write(self, item, operation, payload):
        # A writer can time out on one proposal while other status changes still work.
        with closing(sqlite3.connect(self.path)) as db, db:
            if payload.get("retried"):
                db.execute(
                    "DELETE FROM recovery_writes WHERE item=? AND operation=?", (item, operation)
                )
            else:
                db.execute(
                    "UPDATE recovery_writes SET payload=? WHERE item=? AND operation=?",
                    (json.dumps({**payload, "retried": True}), item, operation),
                )
                return
        raise ValueError("Two attempts to publish the same change left the item unchanged")

    def pending_writes(self, epic=None):
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute(
                "SELECT 'unblock',item,evidence FROM recovery_writes "
                "WHERE ? IS NULL OR epic=? ORDER BY rowid",
                (epic, epic),
            ).fetchall()

    def finish_write(self, item, operation, outcome=None):
        with closing(sqlite3.connect(self.path)) as db, db:
            if outcome and outcome.get("schedule_ready"):
                db.execute(
                    "INSERT OR REPLACE INTO recovered_ready SELECT item,epic,?,NULL FROM recovery_writes "
                    "WHERE item=? AND operation=?",
                    (outcome["schedule_ready"], item, operation),
                )
            removed = db.execute(
                "DELETE FROM recovery_writes WHERE item=? AND operation=?", (item, operation)
            )
            if not removed.rowcount or not outcome:
                return
            self._release_declined_ready(db, item, outcome.get("retry_ready_revision"))
            if outcome.get("recovery_state") in {
                "Waiting",
                "User Action Required",
                "Awaiting Review",
            }:
                self._end_recovery(db, item)

    def open_outages(self):
        with closing(sqlite3.connect(self.path)) as db:
            return {row[0] for row in db.execute("SELECT operation FROM tracker_outages")}

    def set_outage(self, operation, failed):
        with closing(sqlite3.connect(self.path)) as db, db:
            if failed:
                db.execute(
                    "INSERT OR IGNORE INTO tracker_outages(operation) VALUES (?)", (operation,)
                )
            else:
                db.execute("DELETE FROM tracker_outages WHERE operation=?", (operation,))

    def reserve_worker_retry(self, item):
        """Reserve one automatic replacement before handing it to the scheduler."""
        with closing(sqlite3.connect(self.path)) as db, db:
            return self._reserve_worker_retry(db, item)

    @staticmethod
    def _reserve_worker_retry(db, item):
        row = db.execute(
            "INSERT INTO recovery_attempts(item, attempts, worker_retries) VALUES(?,0,1) "
            "ON CONFLICT(item) DO UPDATE SET worker_retries=worker_retries+1 "
            "WHERE worker_retries<2 RETURNING worker_retries",
            (item,),
        ).fetchone()
        return row[0] if row else None

    def reserve_assignment_retry(self, item, operation, original, binding):
        """Persist the admitted input and consume retry allowance in one transaction."""
        with closing(sqlite3.connect(self.path)) as db, db:
            attempt = self._reserve_worker_retry(db, item)
            if attempt is None:
                return None
            changed = db.execute(
                "UPDATE recovery_writes SET payload=? WHERE item=? AND operation=? AND payload=?",
                (
                    json.dumps({"assignment_retry": binding, "attempt": attempt}),
                    item,
                    operation,
                    json.dumps(original),
                ),
            )
            if not changed.rowcount:
                raise ValueError("The saved assignment failure changed before retry reservation")
            return attempt

    def clear_worker_retries(self, item):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE recovery_attempts SET worker_retries=0 WHERE item=?", (item,))
            db.execute(
                "DELETE FROM recovery_attempts WHERE item=? AND attempts=0 AND error_reported=0 AND passes=0",
                (item,),
            )

    def decision_due(self, item):
        """Count assessment reservations and indicate when a deferred check is due."""
        with closing(sqlite3.connect(self.path)) as db, db:
            row = db.execute(
                "INSERT INTO recovery_attempts(item,attempts) VALUES(?,1) "
                "ON CONFLICT(item) DO UPDATE SET attempts=min(3,attempts+1) RETURNING attempts",
                (item,),
            ).fetchone()
            return row[0] > 2

    def report_recovery_error(self, item):
        with closing(sqlite3.connect(self.path)) as db, db:
            return bool(
                db.execute(
                    "INSERT INTO recovery_attempts(item,attempts,error_reported) VALUES(?,0,1) "
                    "ON CONFLICT(item) DO UPDATE SET error_reported=1 WHERE error_reported=0",
                    (item,),
                ).rowcount
            )

    def has_recovery(self, item):
        with closing(sqlite3.connect(self.path)) as db:
            return (
                db.execute("SELECT 1 FROM recovery_attempts WHERE item=?", (item,)).fetchone()
                is not None
            )

    def end_recovery(self, item):
        with closing(sqlite3.connect(self.path)) as db, db:
            self._end_recovery(db, item)

    @staticmethod
    def _end_recovery(db, item):
        db.execute("DELETE FROM recovery_attempts WHERE item=?", (item,))
        db.execute("UPDATE receipts SET state='finished' WHERE item=? AND state='parked'", (item,))

    def exclude(self, event, reason):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(
                "UPDATE receipts SET state='finished', detail='excluded', skip_reason=? "
                "WHERE action=? AND item=? AND evidence=?",
                (reason, *event),
            )

    def preparation_refused(self, event, reason):
        """Discriminate a confirmed no-assignment response from legacy exclusions."""
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(
                "UPDATE receipts SET state='finished', detail='preparation_refused', skip_reason=? "
                "WHERE action=? AND item=? AND evidence=? AND state='started'",
                (reason, *event),
            )

    def register_resume(self, event, record):
        action, item, revision = event
        if action != "ready":
            return False
        binding = record.get("binding") if isinstance(record, dict) else None
        payload = record.get("payload") if isinstance(record, dict) else None
        if not isinstance(binding, dict) or not isinstance(payload, dict):
            return False
        with closing(sqlite3.connect(self.path)) as db, db:
            row = db.execute(
                "SELECT 1 FROM receipts WHERE action='ready' AND item=? AND evidence=? "
                "AND state='finished' AND detail='preparation_refused'",
                (item, revision),
            ).fetchone()
            if not row:
                return False
            inserted = db.execute(
                "INSERT OR IGNORE INTO registered_resumes VALUES(?,?,?,?)",
                (
                    item,
                    revision,
                    json.dumps(binding, sort_keys=True),
                    json.dumps(payload, sort_keys=True),
                ),
            )
            if not inserted.rowcount:
                return False
            db.execute(
                "UPDATE receipts SET state='pending', detail=NULL, skip_reason=NULL "
                "WHERE action='ready' AND item=? AND evidence=? "
                "AND state='finished' AND detail='preparation_refused'",
                (item, revision),
            )
            return True

    def has_preparation_refusal(self, event):
        with closing(sqlite3.connect(self.path)) as db:
            return (
                db.execute(
                    "SELECT 1 FROM receipts WHERE action=? AND item=? AND evidence=? "
                    "AND state='finished' AND detail='preparation_refused'",
                    event,
                ).fetchone()
                is not None
            )

    def registered_resume(self, event):
        action, item, revision = event
        if action != "ready":
            return None
        with closing(sqlite3.connect(self.path)) as db, db:
            row = db.execute(
                "SELECT revision,binding,payload FROM registered_resumes WHERE item=?", (item,)
            ).fetchone()
            if not row:
                return None
            if row[0] != revision:
                db.execute("DELETE FROM registered_resumes WHERE item=?", (item,))
                db.execute(
                    "UPDATE receipts SET state='finished',detail='superseded',recheck_after=NULL "
                    "WHERE action='ready' AND item=? AND evidence=? "
                    "AND state IN ('pending','started','assigned','stopped')",
                    (item, row[0]),
                )
                return None
            return {"binding": json.loads(row[1]), "payload": json.loads(row[2])}

    def reject_registered_resume(self, event, reason):
        _, item, revision = event
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(
                "UPDATE receipts SET state='finished',detail='excluded',skip_reason=? "
                "WHERE action='ready' AND item=? AND evidence=?",
                (reason, item, revision),
            )

    def registered_resume_due(self, event):
        with closing(sqlite3.connect(self.path)) as db:
            return (
                db.execute(
                    "SELECT 1 FROM receipts WHERE action=? AND item=? AND evidence=? "
                    "AND state IN ('pending','started','assigned','stopped')",
                    event,
                ).fetchone()
                is not None
            )

    def activate_registered_resume(self, event, item):
        _, key, revision = event
        with closing(sqlite3.connect(self.path)) as db, db:
            exists = db.execute(
                "SELECT 1 FROM registered_resumes WHERE item=? AND revision=?", (key, revision)
            ).fetchone()
            if not exists:
                return False
            return bool(
                db.execute(
                    "UPDATE receipts SET state='assigned',detail=? "
                    "WHERE action='ready' AND item=? AND evidence=? "
                    "AND state IN ('pending','started','assigned','stopped')",
                    (f"{item.branch} {item.worktree}", key, revision),
                ).rowcount
            )

    @staticmethod
    def _release_declined_ready(db, item, revision):
        if revision:
            # A confirmed retry releases only this Ready revision. A registered
            # workspace still follows its own ownership and admission checks.
            db.execute(
                "DELETE FROM receipts WHERE action='ready' AND item=? AND evidence=? "
                "AND state='finished' AND detail IN ('excluded','preparation_refused') "
                "AND NOT EXISTS (SELECT 1 FROM registered_resumes WHERE item=? AND revision=?)",
                (item, revision, item, revision),
            )

    def route_declined(self, events):
        routed = []
        with closing(sqlite3.connect(self.path)) as db:
            for event in events:
                action, item, revision = event
                if action == "ready":
                    row = db.execute(
                        "SELECT skip_reason FROM receipts WHERE action=? AND item=? AND evidence=? "
                        "AND state='finished' AND detail IN ('excluded','preparation_refused')",
                        event,
                    ).fetchone()
                    if row:
                        reason = row[0] or "The previous attempt returned no assignment."
                        routed.append(
                            (
                                "unblock",
                                item,
                                f"Preparation declined for Ready revision {revision}: {reason}",
                            )
                        )
                        continue
                routed.append(event)
        return routed

    def assigned_revision(self, item, workspace):
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute(
                "SELECT evidence FROM receipts WHERE action='ready' AND item=? "
                "AND state='assigned' AND detail=? ORDER BY rowid DESC LIMIT 1",
                (item.id, f"{item.branch} {workspace}"),
            ).fetchone()
            return row[0] if row else None

    def mark_ready_preparation(self, event, *, native):
        detail = NATIVE_PREPARATION if native else None
        with closing(sqlite3.connect(self.path)) as db, db:
            if (
                db.execute(
                    "UPDATE receipts SET detail=? WHERE action='ready' AND item=? AND evidence=? AND state='started'",
                    (detail, event[1], event[2]),
                ).rowcount
                != 1
            ):
                raise ValueError("The Ready preparation receipt is no longer started")

    def recover(self, restored_items=(), *, manual_recovery=False):
        # The previous controller may have exited between a model write and its receipt.
        # Admissions reconcile through access; unfinished integration stays with merge,
        # whose contract verifies landed work before performing any remaining effects.
        with closing(sqlite3.connect(self.path)) as db, db:
            if manual_recovery:
                db.execute(
                    "UPDATE receipts SET state='manual_review',skip_reason='Interrupted operation requires root inspection' "
                    "WHERE state='started' AND action IN ('ready','merge','reconcile','unblock','epic_check')"
                )
                db.execute(
                    "UPDATE receipts SET state='manual_review',skip_reason=coalesce(detail,'Integration needs root inspection') "
                    "WHERE action='merge' AND state='retry_later'"
                )
            resumable = set(restored_items)
            resumable.update(row[0] for row in db.execute("SELECT item FROM registered_resumes"))
            restored_items = tuple(resumable)
            # The provider can safely retry its conditional operation on a fresh offer.
            db.execute(
                "UPDATE receipts SET state='retry_later', recheck_after=0 "
                "WHERE action='ready' AND state='started' AND detail=? "
                "AND item NOT IN (SELECT item FROM recovery_writes) "
                "AND item NOT IN (SELECT value FROM json_each(?))",
                (NATIVE_PREPARATION, json.dumps(list(restored_items))),
            )
            # Convert an interrupted preparation to one named check. Older controllers
            # may already have queued a check containing the original failure reason.
            for item, revision, detail in db.execute(
                "SELECT item,evidence,detail FROM receipts WHERE action='ready' AND state='started' "
                "AND item NOT IN (SELECT value FROM json_each(?)) "
                "AND item NOT IN (SELECT item FROM recovery_writes)",
                (json.dumps(list(restored_items)),),
            ).fetchall():
                restart_reason = f"Interrupted ready {revision} {detail or ''}"
                previous = db.execute(
                    "SELECT evidence FROM receipts WHERE action='reconcile' AND item=? "
                    "AND instr(evidence, ?)=1 ORDER BY rowid LIMIT 1",
                    (item, f"Interrupted preparation {revision}:"),
                ).fetchone()
                reason = previous[0] if previous else restart_reason
                if previous:
                    db.execute(
                        "DELETE FROM receipts WHERE action='reconcile' AND item=? "
                        "AND evidence=? AND state!='finished'",
                        (item, restart_reason),
                    )
                self._check_assignment(db, item, revision, reason)
            db.execute(
                "INSERT OR IGNORE INTO receipts (action,item,evidence,state,detail) SELECT 'reconcile', item, "
                "'Interrupted ' || action || ' ' || evidence || ' ' || coalesce(detail,''), "
                "'pending', NULL FROM receipts WHERE action='ready' "
                "AND state IN ('started','assigned') "
                "AND item NOT IN (SELECT value FROM json_each(?)) "
                "AND item NOT IN (SELECT item FROM recovery_writes)",
                (json.dumps(list(restored_items)),),
            )
            db.execute(
                "UPDATE receipts SET state='pending' WHERE action='merge' AND state='started'"
            )
            # Old controllers marked uncertain merges finished without a result. Adopt
            # only that exact legacy signature, never a reported success or failure.
            db.execute(
                "UPDATE receipts AS m SET state='pending' WHERE m.action='merge' "
                "AND m.state='finished' AND m.detail IS NULL AND EXISTS ("
                "SELECT 1 FROM receipts AS r WHERE r.action='reconcile' AND r.item=m.item "
                "AND r.evidence='Interrupted merge ' || m.evidence || ' ')"
            )
            db.execute(
                "UPDATE receipts AS r SET state='finished', "
                "detail=coalesce(r.detail || '\n','') || 'Interrupted integration delegated to merge role.' "
                "WHERE r.action='reconcile' AND r.state!='finished' AND EXISTS ("
                "SELECT 1 FROM receipts AS m WHERE m.action='merge' AND m.item=r.item "
                "AND m.state='pending' AND m.detail IS NULL "
                "AND r.evidence='Interrupted merge ' || m.evidence || ' ')"
            )
            # A fresh observation and conditional readback guard interrupted blocker assessments.
            db.execute(
                "UPDATE receipts SET state='finished' WHERE action='unblock' AND state='started'"
            )

            # Adopt a legacy no-op at the next observation of the same blocker.
            db.execute(
                "UPDATE receipts SET state='finished', recheck_after=NULL "
                "WHERE action='unblock' AND state='retry_later' AND detail='Confirmed existing Blocked status.'"
            )

            # Reconciliation inspects current ownership before writing. Resume it
            # if the controller stopped before a result could be recorded.
            db.execute(
                "UPDATE receipts SET state='pending' WHERE action IN ('reconcile','epic_check') AND state='started'"
            )

    @staticmethod
    def _check_assignment(db, item, revision, reason):
        db.execute(
            "UPDATE receipts SET state='checking', skip_reason=? WHERE action='ready' "
            "AND item=? AND evidence=? AND state IN ('started','assigned')",
            (reason, item, revision),
        )
        db.execute(
            "INSERT INTO receipts(action,item,evidence,state) VALUES('reconcile',?,?,'pending') "
            "ON CONFLICT(action,item,evidence) DO UPDATE SET state='pending',detail=NULL,recheck_after=NULL",
            (item, reason),
        )

    def check_stopped_assignment(self, item, revision, reason):
        """Check an interrupted preparation or stopped worker once against its Ready revision."""
        with closing(sqlite3.connect(self.path)) as db, db:
            self._check_assignment(db, item, revision, reason)

    def stopped_assignment_checks(self):
        with closing(sqlite3.connect(self.path)) as db:
            return {
                item: ("reconcile", item, reason)
                for item, reason in db.execute(
                    "SELECT item,skip_reason FROM receipts WHERE action='ready' AND state='checking'"
                )
            }

    def finish_reconciliation(self, event, detail):
        _, item, evidence = event
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(
                "UPDATE receipts SET state='finished', detail=?, recheck_after=NULL "
                "WHERE action=? AND item=? AND evidence=?",
                (detail, *event),
            )
            db.execute(
                "UPDATE receipts SET state='finished',detail='excluded',skip_reason=? "
                "WHERE action='ready' AND item=? AND state='checking' AND skip_reason=?",
                (f"{evidence}. {detail}", item, evidence),
            )
            # A preparation error may occur after a tracker write. First inspect
            # that write. If the observer still offers its Ready revision, route
            # it through the same recovery path as any other failed start.
            db.execute(
                "UPDATE receipts SET state='finished', detail='excluded', skip_reason=? "
                "WHERE action='ready' AND item=? AND state='started' AND "
                "(instr(?, 'Interrupted preparation ' || evidence || ':')=1 OR "
                "instr(?, 'Interrupted ready ' || evidence || ' ')=1)",
                (detail, item, evidence, evidence),
            )

    def assigned(self, event, item, *, supersede_ready_refusal=None):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(
                "UPDATE receipts SET state='assigned',detail=? "
                "WHERE action=? AND item=? AND evidence=?",
                (f"{item.branch} {item.worktree}", *event),
            )
            if supersede_ready_refusal is not None:
                db.execute(
                    "UPDATE receipts SET state='finished',detail='superseded',recheck_after=NULL "
                    "WHERE action='ready' AND item=? AND evidence!=? "
                    "AND state='manual_review' AND skip_reason=?",
                    (item.id, event[2], supersede_ready_refusal),
                )

    def stopped(self, item):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(
                "UPDATE receipts SET state='stopped' WHERE action='ready' AND item=? "
                "AND state='assigned'",
                (item,),
            )

    def stopped_workspace(self, event):
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute(
                "SELECT detail FROM receipts WHERE action=? AND item=? AND evidence=? AND state='stopped'",
                event,
            ).fetchone()
            return row[0] if row else None

    def resume_stopped(self, event):
        with closing(sqlite3.connect(self.path)) as db, db:
            row = db.execute(
                "UPDATE receipts SET state='assigned' WHERE action=? AND item=? "
                "AND evidence=? AND state='stopped' RETURNING detail",
                event,
            ).fetchone()
            return row[0] if row else None

    def release_assignment(self, item):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(
                "UPDATE receipts SET state='finished' "
                "WHERE action='ready' AND item=? AND state='assigned'",
                (item,),
            )
            pending_recovery = db.execute(
                "SELECT 1 FROM receipts WHERE item=? AND action IN ('reconcile','unblock') "
                "AND state!='finished' UNION ALL SELECT 1 FROM recovery_writes WHERE item=? LIMIT 1",
                (item, item),
            ).fetchone()
            if not pending_recovery:
                db.execute("DELETE FROM registered_resumes WHERE item=?", (item,))

    def enqueue(self, event):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(
                "INSERT OR IGNORE INTO receipts (action,item,evidence,state) VALUES (?,?,?,'pending')",
                event,
            )

    def pending_assignment_checks(self):
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute(
                "SELECT action,item,evidence FROM receipts WHERE action='reconcile' AND "
                "state IN ('pending','retry_later') ORDER BY rowid"
            ).fetchall()

    def review_items(self):
        with closing(sqlite3.connect(self.path)) as db:
            return {
                row[0]
                for row in db.execute(
                    "SELECT item FROM receipts WHERE action IN ('merge','reconcile') AND state!='finished'"
                )
            }

    def finish_integration(self, event, detail, check=None):
        with closing(sqlite3.connect(self.path)) as db, db:
            if check:
                db.execute(
                    "INSERT OR IGNORE INTO receipts(action,item,evidence,state) "
                    "VALUES('reconcile',?,?,'pending')",
                    (event[1], check),
                )
            db.execute(
                "UPDATE receipts SET state='finished',detail=? WHERE action=? AND item=? AND evidence=?",
                (detail, *event),
            )

    def pending_handoffs(self):
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute(
                "SELECT action,item,evidence FROM receipts WHERE state='pending' OR "
                "(action IN ('merge','reconcile') AND state='retry_later' AND recheck_after<=?) ORDER BY rowid",
                (time.time(),),
            ).fetchall()

    def recovery_order(self, events):
        """Keep other operation priorities and rotate current blockers fairly."""
        blockers = [event for event in events if event[0] == "unblock"]
        if len(blockers) < 2:
            return events
        with closing(sqlite3.connect(self.path)) as db:

            def last_turn(event):
                return db.execute(
                    "SELECT coalesce(max(recheck_after),0) FROM receipts "
                    "WHERE action='unblock' AND item=?",
                    (event[1],),
                ).fetchone()[0]

            ordered = iter(sorted(blockers, key=last_turn))
        return [next(ordered) if event[0] == "unblock" else event for event in events]

    def next_retry_delay(self, events):
        """Return the earliest outstanding deadline among currently observed events."""
        with closing(sqlite3.connect(self.path)) as db:
            deadlines = []
            for event in events:
                row = db.execute(
                    "SELECT recheck_after FROM receipts WHERE action=? AND item=? AND evidence=? "
                    "AND state='retry_later'",
                    event,
                ).fetchone()
                if row:
                    deadlines.append(row[0])
        return max(0.0, min(deadlines) - time.time()) if deadlines else None

    def previous_assessment(self, event):
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute(
                "SELECT detail FROM receipts WHERE action=? AND item=? AND evidence=?", event
            ).fetchone()
            return row[0] if row else None

    def record_checkpoint(self, item, revision, receipt):
        """Bind the accepted evidence and producing worker in one durable write."""
        with closing(sqlite3.connect(self.path)) as db, db:
            return bool(
                db.execute(
                    "INSERT OR IGNORE INTO receipts(action,item,evidence,state,detail) "
                    "VALUES ('checkpoint',?,?,'finished',?)",
                    (item, revision, json.dumps(receipt)),
                ).rowcount
            )

    def start(self, event):
        # Commit before launch. After a crash, an uncertain mutation needs fresh evidence.
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(
                "INSERT OR IGNORE INTO receipts (action,item,evidence,state) VALUES (?,?,?,'pending')",
                event,
            )
            started = db.execute(
                "UPDATE receipts SET state='started' WHERE action=? AND item=? AND evidence=? "
                "AND (state='pending' OR (action='unblock' AND state='finished') "
                "OR (state='retry_later' AND recheck_after<=?))",
                (*event, time.time()),
            ).rowcount
            if not started or event[0] != "unblock":
                return bool(started)
            reserved = db.execute(
                "INSERT INTO recovery_attempts(item, attempts, passes) VALUES(?,0,1) "
                "ON CONFLICT(item) DO UPDATE SET passes=passes+1 WHERE passes<?",
                (event[1], MAX_RECOVERY_PASSES),
            ).rowcount
            if reserved:
                return True
            db.execute(
                "UPDATE receipts SET state='parked', recheck_after=NULL WHERE action=? AND item=? AND evidence=?",
                event,
            )
            reason = "Recovery pass limit reached. Verify the obstacle and recheck this item after repair."
            db.execute(
                "INSERT INTO latest_unblock VALUES(?,?,?,NULL,1) ON CONFLICT(item) DO UPDATE SET "
                "finished=excluded.finished, detail=excluded.detail || ' ' || coalesce(latest_unblock.detail,''), "
                "retry_at=NULL, failed=1 WHERE instr(coalesce(latest_unblock.detail,''),excluded.detail)<>1",
                (event[1], time.time(), reason),
            )
            return False

    def recheck_parked(self, item):
        """Rearm this item once after an operator or coordinator fixes the obstacle."""
        with closing(sqlite3.connect(self.path)) as db, db:
            changed = db.execute(
                "UPDATE receipts SET state='finished', recheck_after=NULL "
                "WHERE action='unblock' AND item=? AND state='parked'",
                (item,),
            ).rowcount
            if changed:
                db.execute(
                    "UPDATE recovery_attempts SET passes=0, attempts=0 WHERE item=?", (item,)
                )
            return bool(changed)

    def recheck_budget_hold(self, item):
        """Release a budget intervention after the coordinator reviews this item."""
        with closing(sqlite3.connect(self.path)) as db, db:
            return bool(
                db.execute(
                    "UPDATE receipts SET state='pending', recheck_after=? "
                    "WHERE item=? AND state='manual_review' AND skip_reason LIKE 'Budget held for %'",
                    (time.time(), item),
                ).rowcount
            )

    def recheck_native_preparation(self, item, revision, reason):
        """Rearm the exact native preparation failure reviewed by the operator."""
        with closing(sqlite3.connect(self.path)) as db, db:
            return bool(
                db.execute(
                    "UPDATE receipts SET state='retry_later', recheck_after=0 "
                    "WHERE action='ready' AND item=? AND evidence=? AND state='manual_review' "
                    "AND detail=? AND skip_reason=? AND skip_reason NOT LIKE 'Budget held for %'",
                    (item, revision, NATIVE_PREPARATION, reason),
                ).rowcount
            )

    def defer_codex(self, event):
        """Return the operation to its queue without charging a recovery pass."""
        with closing(sqlite3.connect(self.path)) as db, db:
            changed = db.execute(
                "UPDATE receipts SET state=CASE WHEN action IN ('merge','reconcile') "
                "THEN 'pending' ELSE 'retry_later' END,recheck_after=0 "
                "WHERE action=? AND item=? AND evidence=? AND state='started'",
                event,
            ).rowcount
            if changed and event[0] == "unblock":
                db.execute("UPDATE recovery_attempts SET passes=passes-1 WHERE item=?", (event[1],))

    def finish(self, event, detail, *, recheck_in=None, retry_ready_revision=None, failed=False):
        with closing(sqlite3.connect(self.path)) as db, db:
            finished = time.time()
            retry_at = finished + recheck_in if recheck_in is not None else None
            changed = db.execute(
                "UPDATE receipts SET state=?, detail=?, recheck_after=? "
                "WHERE action=? AND item=? AND evidence=?",
                (
                    "retry_later" if recheck_in else "finished",
                    detail,
                    retry_at,
                    *event,
                ),
            )

            if changed.rowcount and event[0] == "unblock":
                if failed:
                    db.execute(
                        "INSERT OR REPLACE INTO unblock_failures SELECT ?,?,? WHERE NOT EXISTS "
                        "(SELECT 1 FROM latest_unblock JOIN unblock_failures USING(item) "
                        "WHERE item=? AND failed=1)",
                        (event[1], finished, detail[:2000], event[1]),
                    )
                db.execute(
                    "INSERT OR REPLACE INTO latest_unblock VALUES(?,?,?,?,?)",
                    (event[1], finished, detail[:2000], retry_at, int(failed)),
                )
                self._release_declined_ready(db, event[1], retry_ready_revision)

    def finished(self, event):
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute(
                "SELECT detail FROM receipts WHERE action=? AND item=? AND evidence=? "
                "AND state='finished'",
                event,
            ).fetchone()
            return row[0] if row else None

    def manual_intervention(self, event, reason):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(
                "INSERT INTO receipts(action,item,evidence,state,skip_reason) VALUES(?,?,?,'manual_review',?) "
                "ON CONFLICT(action,item,evidence) DO UPDATE SET state='manual_review',skip_reason=excluded.skip_reason",
                (*event, reason),
            )

    def manual_interventions(self):
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute(
                "SELECT action,item,evidence,skip_reason FROM receipts WHERE state='manual_review'"
            ).fetchall()
