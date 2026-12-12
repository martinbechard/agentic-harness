"""Fail-closed spending leases published by the non-model usage monitor.

This module enforces permission, not pricing. A publisher must only renew a lease
when complete measurements and the approved allowance permit further spending.
"""

import fcntl
import hashlib
import json
import math
import os
import re
import time
from pathlib import Path

from .codex_circuit import CodexDeferred

MAX_LEASE_SECONDS = 30
MAX_ACCOUNTING_AGE_SECONDS = 60


class SpendingDeferred(CodexDeferred):
    """The item has no current authorization to spend."""


class SpendingGate:
    def __init__(self, path, project, state, *, require_admission=False, durable_budget=False):
        self.require_admission = require_admission
        self.durable_budget = durable_budget
        self.ledger = Path(path).parent / "item-budget-current.json"
        self.failure = Path(path).parent / "spending-failure.json"
        self.state = Path(state).resolve()
        self.admissions = Path(path).parent / "spending-admissions"
        self.path = Path(path)
        self.project = str(Path(project).resolve())
        self.error = Path(state) / "spending-identity-error.txt"

    def block(self, reason):
        self.error.parent.mkdir(parents=True, exist_ok=True)
        self.error.write_text(reason + "\n")

    def check(self, item, *, window_id=None, approval_id=None):
        if self.error.exists():
            raise SpendingDeferred(
                "Spending held: unresolved worker identity requires operator review"
            )
        if not isinstance(item, str) or not item:
            raise SpendingDeferred("Spending protection requires one named item")
        if self.durable_budget:
            return self.check_budget(item)
        try:
            with self.path.open("rb") as stream:
                raw = stream.read(262145)
            if len(raw) > 262144:
                raise ValueError("Oversized spending authorization")
            value = json.loads(raw)
            if (
                not isinstance(value, dict)
                or type(value.get("version")) is not int
                or value["version"] != 2
                or value.get("repository") != self.project
                or not isinstance(value.get("items"), dict)
            ):
                raise ValueError("Invalid spending authorization identity")
            row = value["items"].get(item)
            if not isinstance(row, dict):
                raise TypeError("Item has no spending authorization")
            if not isinstance(row.get("approval_id"), str) or not row["approval_id"]:
                raise ValueError("Item has no explicit budget approval")
            if window_id is not None and row.get("window_id") != window_id:
                raise ValueError("Invocation spending window changed")
            if approval_id is not None and row.get("approval_id") != approval_id:
                raise ValueError("Invocation budget approval changed")
            until = row.get("allow_until")
            issued = row.get("issued_at")
            now = time.time()
            if (
                type(until) not in (int, float)
                or not math.isfinite(until)
                or type(issued) not in (int, float)
                or not math.isfinite(issued)
                or issued > now
                or not 0 < until - issued <= MAX_LEASE_SECONDS
                or until <= now
            ):
                raise ValueError("Item spending authorization expired or is invalid")
            return row
        except (OSError, ValueError, TypeError, RecursionError) as exc:
            raise SpendingDeferred(f"Spending held for {item}: {exc}") from exc

    def check_budget(self, item):
        """Check one fresh checkpoint against its exact canonical approval source."""
        try:
            if self.failure.exists():
                raise ValueError("Accounting failure requires explicit operator review")
            ledger = json.loads(self.ledger.read_text())
            if ledger["repository"] != self.project or ledger.get("error"):
                raise ValueError("Budget ledger identity or health is invalid")
            row = ledger["windows"][ledger["items"][item]]
            if row["item_id"] != item:
                raise ValueError("Budget checkpoint names a different item")
            observed = self.ledger.stat().st_mtime
            if not 0 <= time.time() - observed <= MAX_ACCOUNTING_AGE_SECONDS:
                raise ValueError("Accounting observation is stale")
            budget = row["budget"]
            if row.get("hold") or budget.get("admission_allowed") is not True:
                raise ValueError(budget.get("reason") or row["hold"])
            cap, spent = budget["cap_usd"], budget["spent_usd"]
            if (
                budget.get("status") != "approved"
                or budget.get("telemetry_coverage") != "complete"
                or type(cap) not in (float, int)
                or not math.isfinite(cap)
                or type(spent) not in (float, int)
                or not 0 <= spent < cap
                or type(row["cost_usd"]) not in (float, int)
                or not 0 <= row["cost_usd"] < cap
                or not isinstance(row["approval_id"], str)
                or not row["approval_id"]
                or row["approval_id"] != budget.get("approval_id")
                or not isinstance(row["window_id"], str)
                or not row["window_id"]
                or not isinstance(row["covered_receipts"], list)
                or any(not isinstance(value, str) for value in row["covered_receipts"])
            ):
                raise ValueError("Budget approval or accounting coverage is incomplete")
            relative = Path(row["canonical_path"])
            project = Path(self.project)
            path = project / relative
            if (
                relative.is_absolute()
                or not path.resolve().is_relative_to(project / "backlog")
                or path.is_symlink()
                or hashlib.sha256(str(relative).encode() + b"\0" + path.read_bytes()).hexdigest()
                != row["canonical_revision"]
            ):
                raise ValueError("Canonical item changed after accounting observation")
            return row
        except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError) as exc:
            raise SpendingDeferred(f"Budget held for {item}: {exc}") from exc

    def held(self, item):
        try:
            self.check(item)
        except SpendingDeferred:
            return True
        return False

    def admit(self, item, invocation, folder):
        """Record a paid launch before spawning it; no unobserved retry gets grace."""
        if not self.require_admission:
            return
        self.admissions.mkdir(parents=True, exist_ok=True)
        with (self.admissions / "writer.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            lease = self.check(item)
            window = lease.get("window_id")
            approval = lease.get("approval_id")
            covered = lease.get(
                "covered_receipts" if self.durable_budget else "covered_invocations"
            )
            if (
                not isinstance(window, str)
                or not window
                or len(window) > 200
                or (not self.durable_budget and lease.get("bootstrap_allowed") is not True)
                or not isinstance(covered, list)
                or any(not isinstance(value, str) for value in covered)
            ):
                raise SpendingDeferred("Spending held: no reviewed launch admission")
            folder = Path(folder).resolve()
            if (
                not re.fullmatch(r"[a-f0-9]{32}", invocation)
                or folder != self.state / invocation
                or not (folder / "request.json").is_file()
            ):
                raise SpendingDeferred("Spending held: invalid invocation identity")
            try:
                seen = set()
                for path in self.admissions.glob("*.json"):
                    if path.is_symlink() or path.stat().st_size > 65536:
                        raise ValueError("Unsafe admission receipt")
                    prior = json.loads(path.read_text())
                    if (
                        not isinstance(prior, dict)
                        or prior.get("repository") != self.project
                        or not isinstance(prior.get("invocation_id"), str)
                        or path.stem != prior["invocation_id"]
                        or not re.fullmatch(r"[a-f0-9]{32}", prior["invocation_id"])
                        or not isinstance(prior.get("item_id"), str)
                        or not prior["item_id"]
                        or not isinstance(prior.get("window_id"), str)
                        or not prior["window_id"]
                        or type(prior.get("version")) is not int
                        or prior["version"] not in (1, 2)
                        or (
                            prior["version"] == 2
                            and not (
                                isinstance(prior.get("approval_id"), str) and prior["approval_id"]
                            )
                        )
                        or prior.get("folder") != str(self.state / prior["invocation_id"])
                        or type(prior.get("admitted_at")) not in (int, float)
                        or type(prior.get("bootstrap_deadline")) not in (int, float)
                        or not math.isfinite(prior["admitted_at"])
                        or not 0 < prior["bootstrap_deadline"] - prior["admitted_at"] <= 25
                    ):
                        raise ValueError("Invalid retained admission")
                    if prior["item_id"] == item:
                        seen.add(prior["invocation_id"])
                    if (
                        prior["item_id"] == item
                        and prior["invocation_id"] not in covered
                        and (
                            self.durable_budget
                            or (
                                prior["version"] == 2
                                and prior["approval_id"] == approval
                                and prior["window_id"] == window
                            )
                        )
                    ):
                        raise ValueError("An earlier invocation has no complete usage measurement")
                if self.durable_budget and seen != set(covered):
                    raise ValueError("A measured admission receipt is missing")
                now = time.time()
                receipt = {
                    "version": 2,
                    "repository": self.project,
                    "item_id": item,
                    "window_id": window,
                    "approval_id": approval,
                    "invocation_id": invocation,
                    "folder": str(folder),
                    "admitted_at": now,
                    "bootstrap_deadline": now + 25,
                }
                destination = self.admissions / (invocation + ".json")
                with destination.open("x") as stream:
                    json.dump(receipt, stream, allow_nan=False)
                    stream.flush()
                    os.fsync(stream.fileno())
                descriptor = os.open(self.admissions, os.O_RDONLY)
                try:
                    os.fsync(descriptor)
                finally:
                    os.close(descriptor)
                return window, approval
            except (OSError, ValueError, TypeError) as exc:
                raise SpendingDeferred(f"Spending admission held: {exc}") from exc
