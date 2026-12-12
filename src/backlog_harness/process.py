"""Shell-free subprocesses; commands read HARNESS_REQUEST and write HARNESS_RESULT."""

import asyncio
import codecs
import fcntl
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
import uuid
from dataclasses import asdict
from itertools import pairwise
from pathlib import Path

from .codex_circuit import QUOTA_EXIT, CodexCircuit, CodexDeferred, CodexUsageLimit
from .dispatch_receipts import DispatchReceipts
from .engine import (
    Checkpoint,
    Item,
    Outcome,
    PreparationDeclined,
    RegisteredResume,
    branch_revision,
)
from .log_storage import OUTPUT_LIMIT, append_bounded, log_lock, prune_outputs
from .provider_lock import (
    SUBMISSION_PROTOCOL,
    CoordinationUnavailable,
    decision_protocols,
    provider_lock,
    require_coordinator,
)
from .spending import SpendingDeferred, SpendingGate
from .work_item_provider import configured_provider, validate_blocked_items
from .worker_owner import WorkerOwners, group_alive

DEPENDENCY_STATES = (
    " Use Waiting for items whose only impediment is an unfinished, valid prerequisite. "
    "Record the exact dependency IDs; Waiting is distinct from Blocked and is not Ready. "
    "Use Blocked for a concrete problem requiring help, including missing dependencies, "
    "dependency cycles or an invalid prerequisite. A Blocked prerequisite keeps its direct and indirect dependents Waiting (Queued). Recover the prerequisite itself. "
    "When reconciling lifecycle, move dependency-only Ready or legacy Blocked items to Waiting. "
    "Promote Waiting to Ready only after ALL prerequisites have authoritative verified "
    "delivery evidence and other readiness conditions hold. Where human acceptance is enabled, deliveries awaiting acceptance and prior delivered cycles also satisfy the delivery milestone; use the configured provider’s eligibility rules. A worker success or pending merge is "
    "not completion. Resolve dependency identities across queues, epics and completed archives. "
    "Do not reopen terminal items, clear real blockers, bypass human decisions, or change "
    "Starting, Running, Holding or User Action Required items during this reconciliation. "
    "Use the provider's Waiting status/folder/label convention (backlog/waiting for the "
    "default filesystem status-folders layout; the configured queues for status-field). "
    "Revalidate revisions through provider-native conditional transactions, publish only "
    "owned lifecycle changes and verify readback. Preserve candidates, assignments, history "
    "and unrelated edits; unchanged scans must not append duplicate history."
)


def uses_codex(command):
    return ("-m", "backlog_harness.codex") in pairwise(command)


class Process:
    @classmethod
    async def start(
        cls,
        command,
        request,
        cwd,
        root,
        emit,
        *,
        development_timeout=None,
        ownership_fd=None,
        before_spawn=None,
        probe=None,
        spending=None,
        admission_only_timeout=None,
    ):
        if admission_only_timeout is not None and (
            type(admission_only_timeout) not in (int, float)
            or not 0 < admission_only_timeout < float("inf")
        ):
            raise ValueError("Admission-only execution needs a finite positive timeout")
        if admission_only_timeout is not None and (
            spending is None or not spending.require_admission
        ):
            raise ValueError("Admission-only execution requires durable spending admission")
        item = (
            request.get("target_item")
            or request.get("item", {}).get("id")
            or request.get("submission", {}).get("item_id")
        )
        if spending is not None:
            spending.check(item)
        self = cls()
        self.spending = spending
        self.spending_stop = None
        self.spending_watch = None
        self.admission_window = None
        self.admission_approval = None
        self.emit = emit
        self.question_binding = request.get("question_binding")
        self.id = uuid.uuid4().hex
        state = Path(root)
        state.mkdir(parents=True, exist_ok=True)
        folder = state / self.id
        owners = None
        if development_timeout is not None:
            owners = WorkerOwners(root)
            owners.reserve(self.id, request["item"])
        folder_created = False
        try:
            # Request, output and result can each include private human input.
            folder.mkdir(parents=True, mode=0o700)
            folder_created = True
            self.result = folder / "result.json"
            request_path = folder / "request.json"
            request_path.write_text(json.dumps(request))
            if spending is not None:
                admission = spending.admit(item, self.id, folder)
                if isinstance(admission, tuple):
                    self.admission_window, self.admission_approval = admission
                else:
                    self.admission_window = admission
            self.output_path = folder / "output.log"
            env = {
                **os.environ,
                "HARNESS_REQUEST": str(request_path.resolve()),
                "HARNESS_RESULT": str(self.result.resolve()),
            }
            if spending is not None:
                command = [
                    sys.executable,
                    str(Path(__file__).with_name("spending_worker.py")),
                    *(
                        ["--admission-only", str(admission_only_timeout)]
                        if admission_only_timeout is not None
                        else []
                    ),
                    *(["--pass-fd", str(ownership_fd)] if ownership_fd is not None else []),
                    *(
                        ["--approval-id", self.admission_approval]
                        if self.admission_approval and admission_only_timeout is None
                        else []
                    ),
                    str(spending.path),
                    spending.project,
                    str(state.resolve()),
                    item,
                    str(folder.resolve()),
                    self.admission_window or "",
                    *command,
                ]
            if owners:
                command = [
                    sys.executable,
                    str(Path(__file__).with_name("worker_owner.py")),
                    str(owners.path.resolve()),
                    self.id,
                    str(os.getpid()),
                    str(development_timeout),
                    *command,
                ]
            launch_failed = before_spawn(self.id, request) if before_spawn is not None else None
            try:
                pass_fds = tuple(
                    fd
                    for fd in (
                        ownership_fd,
                        probe.fileno() if probe is not None else None,
                    )
                    if fd is not None
                )
                self.process = await asyncio.create_subprocess_exec(
                    *command,
                    cwd=cwd,
                    env=env,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.STDOUT,
                    start_new_session=True,
                    pass_fds=pass_fds,
                )
            except OSError as error:
                # A failed exec has no running child. Cancellation or connection
                # loss remains uncertain and must not record this proof.
                if launch_failed is not None:
                    launch_failed(error)
                raise
        except BaseException:
            try:
                if owners:
                    owners.forget(self.id)
            finally:
                if folder_created:
                    shutil.rmtree(folder)
            raise
        self.killed = False
        self.exit_reported = False
        self.stop_requested = False
        self.circuit = None
        self.probe = probe
        self.identity = {
            "invocation": self.id,
            "role": request["role"],
            "item": item,
            "pid": self.process.pid,
        }
        self.output = asyncio.create_task(self.read_output())
        self.emit("agent_started", **self.identity)
        if spending is not None and admission_only_timeout is None:
            try:
                spending.check(
                    item, window_id=self.admission_window, approval_id=self.admission_approval
                )
            except SpendingDeferred:
                await self.kill()
                if owners:
                    owners.forget(self.id)
                raise
            self.spending_watch = asyncio.create_task(self.watch_spending())
        return self

    async def watch_spending(self):
        try:
            while self.process.returncode is None:
                self.spending.check(
                    self.identity["item"],
                    window_id=self.admission_window,
                    approval_id=self.admission_approval,
                )
                await asyncio.sleep(1)
        except SpendingDeferred as exc:
            self.spending_stop = str(exc)
            self.emit("spending_stopped", **self.identity, detail=self.spending_stop)
        finally:
            await self.kill()

    async def read_output(self):
        decoder = codecs.getincrementaldecoder("utf-8")("replace")
        root = self.output_path.parent.parent
        with self.output_path.with_name("request.json").open("rb") as active:
            fcntl.flock(active, fcntl.LOCK_SH)
            with log_lock(root):
                self.output_path.touch()
                prune_outputs(root)
            while chunk := await self.process.stdout.read(8192):
                append_bounded(self.output_path, chunk, OUTPUT_LIMIT)
                self.emit("agent_output", invocation=self.id, text=decoder.decode(chunk))
            tail = decoder.decode(b"", final=True)
            if tail:
                self.emit("agent_output", invocation=self.id, text=tail)

    async def kill(self):
        if not self.killed:
            self.killed = True
            self.stop_requested = self.process.returncode is None
            try:
                os.killpg(self.process.pid, signal.SIGKILL)
                self.emit(
                    "agent_group_stopped",
                    **self.identity,
                    reason="stop_requested" if self.stop_requested else "cleanup",
                )
            except ProcessLookupError:
                pass
        await self.process.wait()
        await asyncio.shield(self.output)
        if not self.exit_reported:
            self.exit_reported = True
            if self.circuit is not None:
                self.circuit.finish(self.probe, self.process.returncode)
            self.emit(
                "agent_exited",
                **self.identity,
                exit_code=self.process.returncode,
                stop_requested=self.stop_requested,
            )

        watch = self.spending_watch
        if watch is not None and watch is not asyncio.current_task():
            watch.cancel()
            await asyncio.gather(watch, return_exceptions=True)

    async def response(self):
        # A stopped parent can leave children holding its output pipe open. Observe
        # the parent exit directly, then reap the whole invocation before recovery.
        while self.process.returncode is None:
            await asyncio.sleep(0.02)
        await self.kill()
        if self.spending is not None and self.result.with_name("spending-stop").exists():
            self.spending_stop = "Independent spending watchdog stopped this invocation"
        if self.spending_stop is not None:
            raise SpendingDeferred(self.spending_stop)
        result_state = "missing"
        try:
            if self.circuit is not None and self.process.returncode == QUOTA_EXIT:
                result_state = "codex_usage_limit"
                raise CodexUsageLimit("Codex returned usageLimitExceeded")
            if not self.result.exists():
                return None
            result_state = "invalid"
            value = read_result(self.result)
            result_state = "reported"
            return value
        finally:
            self.emit("agent_result", **self.identity, result_state=result_state)

    async def wait(self):
        try:
            value = await self.response()
        except (ValueError, OSError) as exc:
            return Outcome("failed", detail=f"Invalid agent result: {exc}")
        return decode_outcome(value, self.process.returncode)


def read_result(path):
    if path.stat().st_size > 1_048_576:
        raise ValueError("Agent result exceeds 1 MiB")
    value = json.loads(path.read_text())
    if not isinstance(value, dict):
        raise ValueError("Agent result must be an object")  # noqa: TRY004
    return value


def decode_outcome(value, exit_code):
    if value is None:
        return None
    status = value.get("status")
    if not isinstance(status, str) or status not in {
        "success",
        "failed",
        "user_action_required",
        "waiting",
        "blocked",
        "checkpoint",
    }:
        return Outcome("failed", detail="Invalid agent outcome")
    if exit_code != 0:
        return Outcome("failed", detail="Agent exited unsuccessfully")
    if type(value.get("transient", False)) is not bool:
        return Outcome("failed", detail="transient must be boolean")
    if not isinstance(value.get("detail", ""), str):
        return Outcome("failed", detail="detail must be text")
    return Outcome(
        status, value.get("transient", False), value.get("detail", ""), value.get("handoff")
    )


def validate_recovery_proposal(proposal):
    if not isinstance(proposal, dict) or set(proposal) != {"next_status", "work_item_update"}:
        raise ValueError("Expected a recovery status and optional work item update")
    state = proposal["next_status"]
    if state not in ("Ready", "Queued", "Awaiting Review", "User Action Required"):
        raise ValueError("Assessment must recommend a valid exit from Blocked")
    update = proposal["work_item_update"]
    if update is None:
        return

    def text(value):
        return isinstance(value, str) and bool(value.strip()) and len(value) <= 8000

    if isinstance(update, dict):
        if state == "User Action Required" and set(update) == {"question", "context", "options"}:
            if (
                text(update["question"])
                and text(update["context"])
                and isinstance(update["options"], list)
                and len(update["options"]) <= 12
                and all(text(option) for option in update["options"])
            ):
                return
        elif state == "Awaiting Review" and set(update) == {"branch", "candidate", "instructions"}:
            if (
                text(update["branch"])
                and text(update["candidate"])
                and (update["instructions"] is None or text(update["instructions"]))
            ):
                return
        elif (
            state != "User Action Required"
            and set(update) == {"instructions"}
            and text(update["instructions"])
        ):
            return
    raise ValueError("Invalid work item update for the proposed recovery status")


def retained_next_action(proposal):
    update = proposal.get("work_item_update")
    validate_recovery_proposal({**proposal, "next_status": "Ready"})
    if not update:
        raise ValueError("A retained disposition requires its next action")
    return update["instructions"]


def validate_assessment(proposal):
    if isinstance(proposal, dict) and proposal.get("next_status") == "Queued":
        raise ValueError(
            "Only the tracker can establish an unfinished prerequisite. "
            "Assess the recorded blocker and choose an actionable handoff."
        )
    validate_recovery_proposal(proposal)


class Agents:
    def __init__(self, config, emit):
        self.config, self.emit = config, emit
        self.codex_roles = {
            role for role in ("access", "development", "merge") if uses_codex(config.get(role, ()))
        }
        if self.codex_roles and (
            not config.get("spending_gate") or config.get("spending_admissions") is not True
        ):
            raise ValueError(
                "Paid Codex roles require the item-budget spending gate and durable admissions"
            )
        self.spending = (
            SpendingGate(
                config["spending_gate"],
                config["project"],
                config["state"],
                require_admission=config.get("spending_admissions", False),
                durable_budget=bool(self.codex_roles),
            )
            if config.get("spending_gate")
            else None
        )
        self.workspaces = {}
        self.preparation_details = {}
        self.invocations = {}
        self.scheduling = {"capacity": 1, "mode": "solo", "revision": 0, "request_id": None}
        self.codex_circuit = CodexCircuit(config["state"], emit) if self.codex_roles else None

    def spending_held(self, item):
        return self.spending is not None and self.spending.held(item)

    def item_budget_hold_reason(self, item):
        if self.spending is not None and self.spending.durable_budget:
            try:
                self.spending.check(item)
            except SpendingDeferred as exc:
                reason = str(exc)
                return (
                    reason
                    if reason.startswith("Budget held for ")
                    else f"Budget held for {item}: {reason}"
                )
        return None

    async def request_item_budget(self, item, dispatch_revision):
        """Ask for a missing budget through the deterministic file provider."""
        command = self.failure_question_command()
        if not command:
            return None
        provider = configured_provider(self.config)
        observed = await provider.count(
            {"action": "observe_recovery", "item_id": item},
            "observe_recovery",
            command=command,
        )
        if (
            observed["state"] != "Ready"
            or observed["dispatch_revision"] != dispatch_revision
            or observed.get("item_budget_status") not in {"missing", "invalid"}
        ):
            return None
        action = "apply_recovery"
        result = await provider.count(
            {
                "action": action,
                "item_id": item,
                "revision": observed["revision"],
                "require_missing_budget": True,
                "proposal": {
                    "next_status": "User Action Required",
                    "work_item_update": {
                        "question": "What lifetime budget do you approve for this work item?",
                        "options": [
                            "Approve a USD cap for the recorded scope.",
                            "Request a revised scope and estimate.",
                            "Keep the item on hold.",
                        ],
                        "context": "Review the remaining-work estimate with the coordinator. To approve work, "
                        "record the USD cap, approved scope, approval date and evidence in the item budget approval.",
                    },
                },
            },
            action,
            command=command,
        )
        return result if not result.get("stale") else None

    def stop_restored_spending(self, item, invocation, pid):
        if self.config.get("manual_recovery") or (self.spending and self.spending.durable_budget):
            return False  # The admitted worker retains its independent execution deadline.
        if not self.spending_held(item.id):
            return False
        owner = self.worker_ownership(item=item.id)
        expected = (invocation, item.id, str(Path(item.worktree).resolve()), item.branch, pid)
        if owner != expected:
            self.spending.block("Spending stop cannot confirm restored worker ownership")
            raise RuntimeError("Spending stop cannot confirm restored worker ownership")
        if not group_alive(pid):
            return False
        # A durable PID alone is unsafe after restart: the OS may have reused it.
        try:
            command = subprocess.run(
                ["ps", "-ww", "-p", str(pid), "-o", "command="],
                capture_output=True,
                text=True,
                timeout=2,
                check=True,
            )
            arguments = shlex.split(command.stdout)
            matches = (
                len(arguments) >= 4
                and Path(arguments[1]).name == "worker_owner.py"
                and arguments[2] == str(WorkerOwners(self.config["state"]).path.resolve())
                and arguments[3] == invocation
            )
        except (OSError, ValueError, subprocess.SubprocessError):
            matches = False
        if not matches:
            self.spending.block("Restored process identity could not be verified")
            raise RuntimeError("Spending stop cannot verify the restored process identity")
        try:
            os.killpg(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        self.emit(
            "spending_stopped",
            item=item.id,
            invocation=invocation,
            pid=pid,
            detail="Restored worker has no current spending authorization",
        )
        return True

    def codex_delayed(self, role):
        return role in self.codex_roles and self.codex_circuit.delayed()

    def set_scheduling(self, scheduling):
        """Update the accepted admission context supplied to later agent invocations."""
        self.scheduling = dict(scheduling)

    def scheduling_instruction(self):
        """Explain the narrow authority of the current human-selected admission limit."""
        capacity = self.scheduling["capacity"]
        mode = self.scheduling["mode"]
        return (
            f"The human user selected {mode} scheduling with capacity {capacity} for this "
            "harness run. This choice governs only concurrently admitted Work items and "
            "supersedes project guidance that fixes Work item scheduling to SOLO for this run. "
            "It does not change claim-free restrictions, resource coordination, provider "
            "lifecycle rules, agent collaboration, serial merge checks, or delivery authority."
        )

    def restore_workers(self):
        return WorkerOwners(self.config["state"]).restore()

    def worker_ownership(self, *, item=None, workspace=None):
        return WorkerOwners(self.config["state"]).ownership(item=item, workspace=workspace)

    def release_worker(self, invocation):
        WorkerOwners(self.config["state"]).forget(invocation, *self.worker_result(invocation))

    def worker_result(self, invocation):
        folder = Path(self.config["state"]) / invocation
        try:
            exit_file = folder / "worker-exit"
            code = int(exit_file.read_text())
            outcome = decode_outcome(read_result(folder / "result.json"), code)
            return outcome.status, exit_file.stat().st_mtime
        except (ValueError, OSError):
            return None, None

    def restored_checkpoint(self, invocation, item):
        """Read the launch base and next step bound to this supervised worker's result."""
        folder = Path(self.config["state"]) / invocation
        try:
            request = read_result(folder / "request.json")
            if (
                request.get("role") != "development"
                or request.get("item") != asdict(item)
                or request.get("allow_checkpoint") is not True
            ):
                return None
            base = (request.get("question_binding") or {}).get("worker_base")
            if not isinstance(base, str) or not re.fullmatch(r"[0-9a-f]{40}", base):
                return None
            result = decode_outcome(
                read_result(folder / "result.json"), int((folder / "worker-exit").read_text())
            )
            if result.status == "checkpoint":
                return base, result.detail, result.handoff
        except (OSError, ValueError, AttributeError):
            pass
        return None

    def restored_delivery_succeeded(self, invocation):
        return self.worker_result(invocation)[0] == "success"

    def running_invocations(self):
        return [
            agent.identity
            for agent in self.invocations.values()
            if agent.process.returncode is None
        ]

    def invocation_timeout(self, role, payload):
        if role != "access":
            return self.config.get("scheduling", {}).get(
                "timeout" if role == "development" else "merge_timeout", 3600
            )
        if payload.get("action") == "decision":
            return self.config.get("decision_timeout", 120)
        duration = self.config.get("access_timeout", 120)
        if (payload.get("target_item") or payload.get("item", {}).get("id")) and self.config.get(
            "work_item_provider", {}
        ).get("type") == "file":
            duration = min(
                duration, {"ready": 300, "reconcile": 60}.get(payload.get("action"), duration)
            )
        return duration

    async def start(self, role, payload, cwd=None, *, submission_ownership=None):
        def emit(event, **fields):
            if event == "agent_exited":
                self.invocations.pop(fields["invocation"], None)
            self.emit(event, **fields)

        circuit = self.codex_circuit if role in self.codex_roles else None
        probe = circuit.admit() if circuit is not None else None
        try:
            agent = await Process.start(
                self.config[role],
                {
                    "role": role,
                    "work_item_provider": self.config.get("work_item_provider"),
                    **payload,
                },
                cwd or self.config["project"],
                self.config["state"],
                emit,
                **({"spending": self.spending} if self.spending is not None else {}),
                **(
                    {"development_timeout": self.config.get("scheduling", {}).get("timeout", 3600)}
                    if role == "development"
                    else {}
                ),
                **(
                    {"admission_only_timeout": self.invocation_timeout(role, payload)}
                    if self.spending is not None
                    and (self.config.get("manual_recovery") or self.spending.durable_budget)
                    else {}
                ),
                **({"probe": probe} if probe is not None else {}),
                **(
                    {
                        "ownership_fd": submission_ownership[0],
                        "before_spawn": submission_ownership[1],
                    }
                    if submission_ownership is not None
                    else {}
                ),
            )
        except BaseException:
            if probe is not None:
                circuit.finish(probe, None)
            raise
        agent.circuit = circuit
        self.invocations[agent.id] = agent
        return agent

    async def ask(self, action, *, submission_ownership=None, **payload):
        if submission_ownership is not None and action != "assess_decision":
            raise ValueError("Submission ownership is limited to read-only decision assessment")
        decision = action == "decision"
        identity = {"action": action}
        if action in {
            "assess_recovery",
            "assess_reconciliation",
            "assess_decision",
            "assess_failure_question",
            "assess_failure",
        }:
            # The assessment proposes a change. Publication locks the item and
            # checks the original revision after the recommendation is returned.
            return await self.run_access(
                action,
                payload,
                identity,
                **(
                    {"submission_ownership": submission_ownership}
                    if submission_ownership is not None
                    else {}
                ),
            )
        if decision:
            identity.update(
                decision_id=payload["submission"]["decision_id"],
                item=payload["submission"]["item_id"],
            )
        target = payload.get("target_item") or (payload.get("item") or {}).get("id")
        if decision:
            target = payload["submission"]["item_id"]
        budget = self.config.get("decision_timeout", 120) if decision else None
        transition_deadlines = {"ready": 300, "reconcile": 60}
        if (
            target
            and action in transition_deadlines
            and self.config.get("work_item_provider", {}).get("type") == "file"
        ):
            budget = min(transition_deadlines[action], self.config.get("access_timeout", 120))
            identity["item"] = target
        self.emit("provider_waiting", **identity, timeout_seconds=budget)
        started = False
        try:
            async with asyncio.timeout(budget):
                async with provider_lock(self.config["state"], target):
                    if decision:
                        require_coordinator(self.config, allow_stopped=True)
                    # From here a child may start: timeout is conservatively unknown.
                    started = True
                    return await self.run_access(action, payload, identity)
        except TimeoutError:
            self.emit("provider_timeout", **identity, phase="running" if started else "waiting")
            if not decision:
                phase = "running the agent" if started else "waiting for the item"
                raise RuntimeError(
                    f"{action} timed out {phase}. Check the saved assignment before retrying."
                ) from None
            if not started:
                raise CoordinationUnavailable(
                    "Decision timed out waiting for provider access; no provider mutation was "
                    "attempted. Retain and retry the identical saved submission."
                ) from None
            raise RuntimeError(
                "Decision provider timed out; persistence is unconfirmed. Retain and retry "
                "the identical saved submission to recover its recorded outcome."
            ) from None

    async def run_access(self, action, payload, identity, *, submission_ownership=None):
        if self.config.get("manual_recovery") and action == "ready":
            payload["instruction"] = (
                self.scheduling_instruction()
                + " Prepare only the named Ready item. Verify its current provider record, unresolved decisions, "
                "prerequisites and assigned workspace. Reuse its existing branch and candidate when valid; "
                "create a workspace only when none is assigned. Preserve dirty work and outstanding gates. "
                "Do not reconcile lifecycle, recover failures, change backlog status, integrate or launch work. "
                "If the item is not safely ready, return an empty items list and a concrete detail for root intervention. "
                "Otherwise return the verified item ID, branch and absolute worktree."
            )
        self.emit("provider_request", action=action)
        cwd = payload.pop("cwd", None)
        agent = await self.start(
            "access",
            {"action": action, **payload},
            cwd,
            **(
                {"submission_ownership": submission_ownership}
                if submission_ownership is not None
                else {}
            ),
        )
        self.emit(
            "provider_started",
            **identity,
            invocation=agent.id,
            role="access",
            pid=agent.process.pid,
        )
        try:
            result = await asyncio.wait_for(
                agent.response(),
                None
                if action in {"decision", "unblock"}
                else self.config.get("access_timeout", 120),
            )
            if agent.process.returncode != 0 or not isinstance(result, dict):
                raise RuntimeError("Work item access agent failed")
            required = {
                "blocked_count": "blocked_count",
                "blocked_items": "items",
                "observe_recovery": "state",
                "apply_recovery": "state",
                "unblock": "status",
                "assess_recovery": "next_status",
                "assess_failure_question": "next_status",
                "assess_reconciliation": "next_status",
                "assess_decision": "action",
                "reconcile": "status",
                "ready": "items",
                "status": "status",
                "failure": "transient",
                "assess_failure": "transient",
                "epic_complete": "complete",
                "hold": "updated",
                "escalate": "status",
                "decision": "status",
            }[action]
            if required not in result:
                raise ValueError(f"Provider response missing {required}")
            if (
                action in {"failure", "assess_failure", "epic_complete", "hold"}
                and type(result[required]) is not bool
            ):
                raise ValueError(f"Provider {required} must be boolean")
            if action == "escalate" and (
                result["status"] not in ("user_action_required", "superseded")
                or not isinstance(result.get("detail"), str)
                or not result["detail"].strip()
            ):
                raise ValueError(
                    "Failure escalation requires a confirmed question or newer disposition"
                )
            if action == "hold" and not result["updated"]:
                raise RuntimeError("Provider did not put item on hold")
            if action == "status" and not isinstance(result["status"], str):
                raise ValueError("Provider status must be text")
            if action == "blocked_count" and (
                type(result[required]) is not int or result[required] < 0
            ):
                raise ValueError("Provider blocked_count must be a nonnegative integer")
            if action in {"unblock", "reconcile"} and (
                result["status"] not in ("success", "failed", "user_action_required")
                or not isinstance(result.get("detail"), str)
                or set(result) != {"status", "detail"}
            ):
                raise ValueError("Invalid unblock result")
            self.emit("provider_response", action=action)
            return result
        except TimeoutError:
            raise RuntimeError("Work item access agent timed out") from None
        finally:
            await agent.kill()

    async def ready(self, limit, epic, outside, excluded, scheduling=None, target=None):
        if scheduling is not None:
            self.set_scheduling(scheduling)
        response = await self.ask(
            "ready",
            **({"target_item": target} if target else {}),
            limit=limit,
            epic=epic,
            outside=outside,
            excluded=excluded,
            workspaces=[w for w in self.workspaces.values() if target is None or w["id"] == target],
            instruction=self.scheduling_instruction()
            + (
                f" Limit all selection, reconciliation and preparation to {target}. If no assignment can "
                "start, return the concrete reason in detail. "
                if target
                else ""
            )
            + DEPENDENCY_STATES
            + " Reconcile lifecycle before selecting ready items. For filesystem providers, "
            "inspect the configured primary backlog and committed checkpoints in assigned "
            "worktrees, including assignments discoverable through provider records after a "
            "harness restart. When a checkpoint establishes a newer waiting state (User Action "
            "Required, Waiting, Blocked, or Holding), publish a lifecycle-only update on the configured "
            "primary branch through the provider's conditional transaction procedure. This "
            "caller authorizes that main-side lifecycle reconciliation independently of product "
            "acceptance or integration; do not merge or cherry-pick unfinished product changes. "
            "Preserve the exact question, decision identities, candidate, assignment, history "
            "and evidence, including recorded blocker reason, owner, next action and waiting time. "
            "Preserve unrelated working-tree and index contents; commit only the owned lifecycle "
            "paths. Compare revision history, not timestamps or status precedence alone: "
            "a stale historical branch must not reopen delivered completion or undo a newer "
            "human answer, cancellation, or resumption. A newer answer or stored Ready label is "
            "not proof that a pending question is resolved: verify that the exact answer "
            "satisfies that question and its conditions before reconciling the assignment "
            "or dispatching it. If main records an answer and the saved assignment has an "
            "older wording, read the named item's observe_recovery through the configured "
            "file recovery command when available. Its answered_assignment identifies the "
            "original request, answered wording, exact typed decision, branch and checkpoint. "
            "For decision.kind allow, preserve the actual Allow choice and approved question; "
            "decision.answer is null and must not be replaced with invented answer text. "
            "For decision.kind answer, preserve decision.answer exactly. Older bindings use "
            "the answer field. A dependency-delayed choice is provided only after verified Ready "
            "promotion; do not treat a saved receipt or Waiting outcome as dispatch authority. Apply "
            "only the user's answer and its limits. For older records without a binding, "
            "check the actual referenced fixture or artifact and the revision the user answered. "
            "A wording difference alone is insufficient to reopen a question. "
            "A changed scope, partial answer or conflicting resolution "
            "must remain excluded with both versions preserved until the conflict is resolved. "
            "Never publish dirty worktree evidence "
            "as a committed checkpoint or mutate an excluded active assignment. If authority "
            "or competing revisions are ambiguous, preserve both, exclude unsafe dispatch, "
            "and report the concrete conflict and next action. Do not claim reconciliation "
            "succeeded when only an exclusion or activity note was recorded. Read back and "
            "verify the published lifecycle, question and revision before reporting success. "
            "Unchanged repeat scans must not append duplicate history or create no-op commits. "
            "Prepare each eligible Ready item from its current published revision. When it has "
            "no prior assignment, create its own branch and worktree. A copy in the delivery "
            "branch of a different work item is discovery history and supplies no assignment. "
            "Distinguish an absent prior assignment from conflicting evidence about an existing one. "
            "For a saved assignment, reuse its exact branch and worktree. A file provider's "
            "answered_assignment binds a committed answer to the exact pending question and "
            "checkpoint. Apply that answer and its limits to the owned item, commit the lifecycle "
            "update and read back the exact decision ID and resolved question before returning "
            "the assignment. Preserve candidate commits, progress and unrelated edits. "
            "A current Ready Recovery Plan may explicitly assign a workspace reconciliation "
            "as the developer's first step. In that case, verify the assignment and current "
            "authority, preserve the local bytes, and return that assignment for the repair. "
            "Do not require this assigned repair to finish before dispatch. The developer "
            "must reconcile and read back the owned item before dependent product work. "
            "If the decision conflicts or this repair is not authorized, omit the item "
            "and give the reason. "
            "A retry_blocked decision authorizes a fresh blocker check. Carry its exact comment "
            "and decision ID into the saved assignment. Preserve dependencies and approval gates. "
            "If the named Ready item cannot start, publish its specific impediment: Waiting for a "
            "progressing prerequisite, User Action Required for a pending human decision, or Blocked "
            "for an obstacle requiring intervention. Revalidate ownership and revision before writing. "
            "Do not mark items running "
            "during selection; the development agent does that when starting.",
        )
        try:
            items = [Item(**item) for item in response["items"]]
        except (TypeError, KeyError) as exc:
            raise ValueError(
                "Provider items must contain id, absolute worktree, and branch"
            ) from exc
        if (
            target
            and not items
            and isinstance(response.get("detail"), str)
            and response["detail"].strip()
        ):
            raise PreparationDeclined(response["detail"].strip())
        if self.config.get("compact_development"):
            for item in items:
                self.preparation_details.pop(item, None)
            detail = response.get("detail")
            if len(items) == 1 and isinstance(detail, str) and 0 < len(detail) <= 2048:
                self.preparation_details[items[0]] = detail
        self.workspaces.update({item.id: item.__dict__ for item in items})
        return items

    async def blocked_count(self, *, epic, excluded):
        return (
            await self.ask(
                "blocked_count",
                epic=epic,
                excluded=excluded,
                instruction="Read the configured work item provider and count only Blocked items "
                "in the requested epic (all active queues if epic is null), excluding assigned IDs. "
                "This is read-only. Do not include Waiting, Holding, User Action Required, "
                "or terminal items.",
            )
        )["blocked_count"]

    async def blocked_items(self, *, epic, excluded):
        response = await self.ask(
            "blocked_items",
            epic=epic,
            excluded=excluded,
            instruction="Read the same tracker, queue paths, scope and exclusions as blocked_count. "
            "List each directly Blocked item once with its provider ID, display title and current "
            "revision. Use a committed file content hash or the issue version. Preserve its exact "
            "identity across subsequent reads. Do not change the tracker.",
        )
        return validate_blocked_items(response.get("items"), excluded)

    @staticmethod
    def recovery_result(observation, proposal, result):
        state = result.get("state")
        if result.get("stale"):
            return {"status": "superseded", "detail": result["detail"]}
        expected = {"Queued": "Waiting"}.get(proposal["next_status"], proposal["next_status"])
        if state != expected or state not in {
            "Ready",
            "Waiting",
            "Awaiting Review",
            "User Action Required",
        }:
            raise ValueError("The tracker did not confirm the recommended recovery transition")
        outcome = {
            "status": "user_action_required"
            if result["state"] == "User Action Required"
            else "success",
            "detail": result["detail"],
        }
        if (
            result["state"] == "Ready"
            and observation["state"] == "Ready"
            and result.get("confirmed_revision") == observation["revision"]
        ):
            outcome["retry_ready_revision"] = observation["dispatch_revision"]
        outcome["recovery_state"] = state
        return outcome

    async def publish_recovery(self, target, payload, store, operation, resumed=False):
        original, proposal = payload["observation"], payload["proposal"]
        expected = {"Queued": "Waiting"}.get(proposal["next_status"], proposal["next_status"])
        revision = original["revision"]

        def finish(result):
            outcome = self.recovery_result(original, proposal, result)
            if outcome.get("recovery_state") == "Ready" and not self.config.get(
                "evidence_dispatch"
            ):
                outcome["schedule_ready"] = result["dispatch_revision"]
            if store:
                store.finish_write(target, operation, outcome)
            return outcome

        def verified(record):
            return record["state"] == expected and record.get("handoff_confirmed") is True

        if resumed:
            current = await self.read_recovery(target, proposal, operation, payload.get("epic"))
            if current.get("in_scope") is False:
                return finish({"stale": True, "detail": "Item moved outside the selected epic."})
            if verified(current):
                return finish(
                    {
                        "state": expected,
                        "detail": f"Confirmed {expected} for {target}.",
                        "confirmed_revision": current["revision"],
                        "dispatch_revision": current["dispatch_revision"],
                    }
                )
            if current["revision"] != revision or current["state"] != original["state"]:
                if type(current.get("current_update")) is not bool:
                    raise ValueError("Tracker could not identify who made the latest change")
                if not current["current_update"] or current["state"] not in {
                    expected,
                    original["state"],
                }:
                    return finish(
                        {
                            "state": current["state"],
                            "stale": True,
                            "detail": "A newer tracker change superseded the pending update.",
                        }
                    )
                revision = current["revision"]
            elif not payload.get("decision_fallback"):
                store.retry_unchanged_write(target, operation, payload)

        try:
            result = await self.ask(
                "apply_recovery",
                target_item=target,
                revision=revision,
                proposal=proposal,
                recovery_update_id=operation,
                **({"epic": payload["epic"]} if payload.get("epic") else {}),
                instruction="Publish only the supplied status and missing handoff on this named item. "
                "Check the selected epic, exact revision, prerequisites and assignment before writing. If the item left scope or another actor "
                "changed the record, preserve it and report stale=true. Record recovery_update_id with "
                "the change. If the correct handoff is already present, return without a write. Where several writes are necessary, publish the handoff before the status. "
                "If finishing this same update, fill only missing information. Verify any existing "
                "question or review candidate for a status-only change. Return the stored state, detail "
                "and stale flag after committed readback. Use Waiting for Queued. Do not assess or do the work.",
            )
        except (RuntimeError, ValueError, OSError):
            if store:
                current = await self.read_recovery(target, proposal, operation, payload.get("epic"))
                if (
                    not payload.get("decision_fallback")
                    and current["revision"] == original["revision"]
                    and current["state"] == original["state"]
                ):
                    store.finish_write(target, operation)
            raise
        if type(result.get("stale")) is not bool or not isinstance(result.get("detail"), str):
            raise ValueError("Incomplete recovery write acknowledgement")
        current = await self.read_recovery(target, proposal, operation, payload.get("epic"))
        if current.get("in_scope") is False:
            return finish({"stale": True, "detail": "Item moved outside the selected epic."})
        if verified(current):
            return finish(
                {
                    "state": expected,
                    "detail": result["detail"],
                    "confirmed_revision": current["revision"],
                    "dispatch_revision": current["dispatch_revision"],
                }
            )
        if current["revision"] == original["revision"] and current["state"] == original["state"]:
            # A completed independent read proves that this attempt made no change.
            if store and not payload.get("decision_fallback"):
                store.finish_write(target, operation)
            raise ValueError("Independent tracker read did not confirm the recovery handoff")
        if current.get("current_update") is False:
            return finish(
                {
                    "state": current["state"],
                    "stale": True,
                    "detail": "A newer tracker change superseded the pending update.",
                }
            )
        raise ValueError("The tracker update is incomplete; its handoff will be checked again")

    @staticmethod
    def matches_saved_answer(request, observation, revision, answer):
        return (
            bool(revision)
            and observation["state"] == "Ready"
            and observation["revision"] == revision
            and ("epic" not in request or observation.get("in_scope") is True)
            and not observation.get("answer_copy_conflict")
            and observation.get("answered_assignment") == answer
        )

    async def resume_interrupted_answer(
        self, tracker, command, request, observation, revision, answer
    ):
        if observation.get("interrupted_answer_copy") is not True or not self.matches_saved_answer(
            request, observation, revision, answer
        ):
            return False
        scope = {"epic": request["epic"]} if "epic" in request else {}
        async with provider_lock(self.config["state"], request["item_id"]):
            result = await tracker.count(
                {
                    "action": "apply_recovery",
                    "item_id": request["item_id"],
                    **scope,
                    "revision": revision,
                    "resume_worker_answer": answer,
                },
                "apply_recovery",
                command=command,
            )
        if result["state"] != "Ready" or result.get("stale"):
            raise ValueError("The interrupted assignment answer is no longer eligible for replay")
        return True

    async def publish_file_recovery(
        self, target, payload, tracker, command, store=None, operation=None, resumed=False
    ):
        observation, proposal = payload["observation"], payload["proposal"]
        confirmation = (
            {"expected_answer": observation["answered_assignment"]}
            if "answered_assignment" in observation and proposal["next_status"] == "Ready"
            else {}
        )
        scope = {"epic": payload["epic"]} if payload.get("epic") else {}
        request = {"action": "observe_recovery", "item_id": target, **scope}

        def finish(result):
            outcome = self.recovery_result(observation, proposal, result)
            if store:
                if outcome.get("recovery_state") == "Ready":
                    outcome["schedule_ready"] = result["dispatch_revision"]
                store.finish_write(target, operation, outcome)
            return outcome

        async def read_handoff():
            current = await tracker.count(
                {**request, "expected_proposal": proposal, **confirmation},
                "observe_recovery",
                command=command,
            )
            if scope and type(current.get("in_scope")) is not bool:
                raise ValueError("Tracker did not confirm the selected epic")
            return current

        async def confirmed_result(current):
            if current.get("in_scope") is False:
                return finish({"stale": True, "detail": "Item moved outside the selected epic."})
            wanted = {"Queued": "Waiting"}.get(proposal["next_status"], proposal["next_status"])
            if confirmation and current["revision"] != observation["revision"]:
                raise ValueError(
                    "The primary revision changed before confirmation of the bound assignment answer"
                )
            if current["state"] == wanted:
                confirmed = current.get("handoff_confirmed")
                if confirmed is None:
                    if confirmation:
                        raise ValueError("Tracker did not verify the bound assignment answer")
                    # Older commands require an independent read of the same item version.
                    observed = await self.read_recovery(
                        target, expected=proposal, epic=payload.get("epic")
                    )
                    if observed["revision"] != current["revision"] or observed["state"] != wanted:
                        raise ValueError("Work item changed during recovery verification")
                    confirmed = observed.get("handoff_confirmed")
                    if observed.get("in_scope") is False:
                        return finish(
                            {"stale": True, "detail": "Item moved outside the selected epic."}
                        )
                if type(confirmed) is not bool:
                    raise ValueError("Tracker did not verify the recovery handoff")
                if confirmed:
                    return finish(
                        {
                            **current,
                            "confirmed_revision": current["revision"],
                            "detail": f"Confirmed {wanted} for {target}.",
                        }
                    )
            if confirmation and current["revision"] == observation["revision"]:
                raise ValueError("Tracker did not verify the bound assignment answer")
            return finish(
                {
                    "state": current["state"],
                    "stale": True,
                    "detail": "The current tracker record superseded the pending update.",
                }
            )

        if resumed:
            current = await read_handoff()
            if (
                confirmation
                and current.get("handoff_confirmed") is False
                and (
                    current["state"] == "Ready"
                    and current["revision"] == observation["revision"]
                    and current.get("in_scope") is not False
                )
            ):
                latest = await tracker.count(request, "observe_recovery", command=command)
                answer = confirmation["expected_answer"]
                if await self.resume_interrupted_answer(
                    tracker, command, request, latest, observation["revision"], answer
                ):
                    readback = await read_handoff()
                    if readback["revision"] != observation["revision"]:
                        raise ValueError("The primary revision changed during answer replay")
                    return await confirmed_result(readback)
                if latest.get("interrupted_answer_copy") or not self.matches_saved_answer(
                    request, latest, observation["revision"], answer
                ):
                    raise ValueError(
                        "The pending answer does not match the retained assignment binding"
                    )
                # A crash before the journal was created leaves the original answer eligible to copy.
            elif confirmation or (
                current.get("in_scope") is False
                or current["revision"] != observation["revision"]
                or current["state"] != observation["state"]
                or current.get("resumed")
            ):
                return await confirmed_result(current)
            if not confirmation:
                store.retry_unchanged_write(target, operation, payload)
        try:
            async with provider_lock(self.config["state"], target):
                result = await tracker.count(
                    {
                        "action": "apply_recovery",
                        **scope,
                        "item_id": target,
                        "revision": observation["revision"],
                        "proposal": proposal,
                        **(
                            {"answered_assignment": observation["answered_assignment"]}
                            if "answered_assignment" in observation
                            and proposal["next_status"] == "Ready"
                            else {}
                        ),
                    },
                    "apply_recovery",
                    command=command,
                )
        except (RuntimeError, ValueError, OSError):
            if store and not confirmation:
                current = await tracker.count(request, "observe_recovery", command=command)
                if (
                    current["revision"] == observation["revision"]
                    and current["state"] == observation["state"]
                ):
                    store.finish_write(target, operation)
            raise
        if (store or confirmation) and result["state"] == "Ready" and not result.get("stale"):
            return await confirmed_result(await read_handoff())
        return finish(result)

    async def read_recovery(self, target, expected=None, operation=None, epic=None):
        result = await self.ask(
            "observe_recovery",
            target_item=target,
            **({"epic": epic} if epic else {}),
            **({"expected_proposal": expected} if expected else {}),
            **({"recovery_update_id": operation} if operation else {}),
            instruction="Read only this named item from the authoritative tracker. Return its "
            "current membership (in_scope) if an epic was supplied, display title, lifecycle state, exact revision, dispatch revision, and IDs "
            "of valid unfinished prerequisites. Include the recorded blocker reason in plain language if available. Use Waiting for Queued and User Action Required "
            "for the user decision state. Use the observed item revision for dispatch_revision "
            "if the tracker has no separate scheduling version. Never invent a missing record. "
            "When given an expected proposal, check that the recorded state has a usable handoff "
            "and includes all requested additions. For a user decision verify its open question, "
            "context and choices. Return handoff_confirmed for that check. When supplied an update ID, "
            "set current_update only if the latest relevant change belongs to that exact write. "
            "A historical marker left after a newer answer or decision is insufficient.",
        )
        if any(
            not isinstance(result.get(k), str) or not result[k].strip()
            for k in ("state", "revision", "dispatch_revision", "title")
        ):
            raise ValueError("Incomplete recovery observation")
        if epic and type(result.get("in_scope")) is not bool:
            raise ValueError("Tracker did not confirm the selected epic")
        deps = result.get("unfinished_prerequisites")
        if not isinstance(deps, list) or any(
            not isinstance(key, str) or not key.strip() for key in deps
        ):
            raise ValueError("Invalid observed prerequisites")
        return result

    async def unblock(
        self,
        *,
        epic,
        excluded,
        target=None,
        evidence=None,
        previous_assessment=None,
        decision_due=None,
        recovery_store=None,
    ):
        settings = self.config.get("work_item_provider") or {}
        if not isinstance(target, str) or not target.strip():
            raise ValueError("Recovery requires a named work item")
        command = settings.get("recovery_command")
        saved = recovery_store.saved_write(target) if recovery_store else None
        if saved:
            operation, payload = saved
            if payload.get("file_writer"):
                if not command:
                    raise ValueError(
                        "The pending update needs its configured file recovery command"
                    )
                return await self.publish_file_recovery(
                    target,
                    payload,
                    configured_provider(self.config),
                    command,
                    recovery_store,
                    operation,
                    resumed=True,
                )
            return await self.publish_recovery(
                target, payload, recovery_store, operation, resumed=True
            )
        if not command and SUBMISSION_PROTOCOL in decision_protocols(self.config):
            raise RuntimeError("File recovery requires a conditional recovery provider")
        if command:
            tracker = configured_provider(self.config)
            observation = await tracker.count(
                {
                    "action": "observe_recovery",
                    "item_id": target,
                    **({"epic": epic} if epic else {}),
                    **(
                        {"reconciliation": {"evidence": evidence}}
                        if self.config.get("evidence_dispatch") and evidence
                        else {}
                    ),
                },
                "observe_recovery",
                command=command,
            )
        else:
            observation = await self.read_recovery(target, epic=epic)
        if epic and observation.get("in_scope") is not True:
            if observation.get("in_scope") is False:
                return {
                    "status": "superseded",
                    "detail": "Item moved outside the selected epic.",
                }
            raise ValueError("Tracker did not confirm the selected epic")
        if observation.get("answer_copy_conflict") or observation.get("interrupted_answer_copy"):
            raise ValueError(
                "The worker answer journal requires its original saved publication binding"
            )
        if command and (observation.get("reconciliation") or {}).get("facts", {}).get("followups"):
            return await self.reconcile_file(target, evidence, command)
        if observation.get("resumed"):
            state = observation["state"]
            return {
                "status": "success",
                "recovery_state": state,
                "detail": f"Finished publishing {state} for {target}.",
                **(
                    {"schedule_ready": observation["dispatch_revision"]}
                    if state == "Ready" and not self.config.get("evidence_dispatch")
                    else {}
                ),
            }
        issue = observation.get("scheduling_issue")
        current_issue = bool(
            issue and evidence == f"{issue} (item version {observation['dispatch_revision']})"
        )
        if (
            not command
            and settings.get("type") == "file"
            and self.config.get("evidence_dispatch")
            and observation["state"] in {"Ready", "Waiting"}
        ):
            # The eligibility observer owns the dispatch version; the record reader
            # owns the revision used to guard the subsequent write.
            tracker = configured_provider(self.config)
            offered = await tracker.dispatch_events(epic=None, outside=False, excluded=excluded)
            for action, key, version in offered:
                if key != target:
                    continue
                if action == "ready":
                    observation["dispatch_revision"] = version
                elif action == "unblock" and version == evidence:
                    current_issue = True
                    observation["scheduling_issue"] = version.split(" (item version ", 1)[0]
        if observation["state"] not in {"Blocked", "Ready"} and not (
            observation["state"] == "Waiting" and current_issue
        ):
            return {
                "status": "success",
                "detail": f"Item already moved to {observation['state']}",
            }
        if (
            observation["state"] == "Ready"
            and not current_issue
            and not (evidence or "").startswith(
                f"Preparation declined for Ready revision {observation['dispatch_revision']}: "
            )
        ):
            return {
                "status": "success",
                "detail": "Ready revision changed; refresh scheduling.",
                **(
                    {"schedule_ready": observation["dispatch_revision"]}
                    if not self.config.get("evidence_dispatch")
                    else {}
                ),
            }
        if observation.get("unfinished_prerequisites"):
            proposal = {"next_status": "Queued", "work_item_update": None}
        elif (
            command
            and observation["state"] == "Ready"
            and observation.get("answered_assignment")
            and not issue
        ):
            # Preserve the revision that binds the answer to its assigned branch.
            proposal = {"next_status": "Ready", "work_item_update": None}
        else:
            if decision_due and decision_due(target):
                if observation["state"] == "Ready" and not current_issue:
                    diagnostic = (
                        f"Assignment preparation still needs repair for {target}. {evidence}"
                    )
                    if previous_assessment != diagnostic:
                        raise RuntimeError(diagnostic)
                    version = observation["dispatch_revision"]
                    return {
                        "status": "success",
                        "detail": f"Retrying the saved assignment after backoff. {evidence}",
                        "retry_ready_revision": version,
                        "schedule_ready": version,
                    }
                reason = issue or observation.get("blocker_reason") or "No usable recovery handoff."
                diagnostic = f"Recovery assessment deferred for {target}. {reason}"
                if previous_assessment != diagnostic:
                    raise RuntimeError(diagnostic)
            proposal = await self.ask(
                "assess_recovery",
                target_item=target,
                observation=observation,
                evidence=evidence,
                previous_assessment=previous_assessment,
                instruction=(
                    "Inspect this item, its existing instructions, prerequisites, saved assignment and actual attempts. "
                    "Return only next_status and work_item_update. Choose the correct next_status even if the "
                    "status change is the entire next step. Set work_item_update to null whenever the record "
                    "already contains what the next actor needs. Do not supply a rationale or activity report. "
                    "If new instructions are necessary, write them to the agent who will do the work: name its "
                    "first action and how it can verify the result. You only recommend; the harness writes "
                    "and dispatches. Do not do the work or edit the record. "
                    "Choose Ready for a runnable task. Assess likelihood using previous attempts; do not "
                    "repeat an ineffective plan. Use the current reconciliation finding and recorded human answer. "
                    "Choose Awaiting Review for a saved candidate needing review or integration. Supply the "
                    "branch and full candidate commit if its Integration Evidence header does not identify them. "
                    "Choose User Action Required for a specific decision only the user can make. Supply its "
                    "question, context and choices if an equivalent open request is missing. "
                    "A known repair to the assigned workspace is runnable work. Choose Ready even when the original task cannot start. Give the developer an explicit first step when older instructions require the repair before dispatch. Preserve dirty work and approvals. When the assignment already has a matching answer, use it. A failed technical handoff is a repair for the harness. If no safe repair or specific human choice can be established, return Keep with the concrete next technical check in work_item_update.instructions."
                ),
            )
            if isinstance(proposal, dict) and proposal.get("next_status") == "Keep":
                return {"status": "success", "detail": retained_next_action(proposal)}
            validate_assessment(proposal)
        payload = {"observation": observation, "proposal": proposal, "epic": epic}
        operation = uuid.uuid4().hex
        # A worker answer needs a controller receipt because its journal is outside the primary checkout.
        bound_answer = "answered_assignment" in observation and proposal["next_status"] == "Ready"
        store = (
            recovery_store
            if bound_answer or not (command and self.config.get("evidence_dispatch"))
            else None
        )
        if command:
            payload["file_writer"] = True
        if store:
            store.save_write(target, epic, evidence or observation["revision"], operation, payload)
        if command:
            return await self.publish_file_recovery(
                target, payload, tracker, command, store, operation
            )
        return await self.publish_recovery(target, payload, store, operation)

    def question_binding(self, item):
        """Pin the backlog and the assigned branch before starting development."""
        command = (self.config.get("work_item_provider") or {}).get("recovery_command")
        if not command:
            return {}
        try:
            revisions = subprocess.run(
                [
                    "git",
                    "-C",
                    self.config["project"],
                    "rev-parse",
                    "HEAD",
                    "refs/heads/" + item.branch,
                ],
                check=True,
                capture_output=True,
                text=True,
                timeout=5,
            ).stdout.splitlines()
        except (OSError, subprocess.SubprocessError):
            return {}
        main_base, worker_base = revisions
        return {"question_binding": {"main_base": main_base, "worker_base": worker_base}}

    async def committed_question(self, target, invocation):
        command = (self.config.get("work_item_provider") or {}).get("recovery_command")
        if not command or not re.fullmatch(r"[0-9a-f]{32}", invocation):
            return None
        folder = Path(self.config["state"]) / invocation
        if self.worker_result(invocation)[0] != "user_action_required":
            return None
        request = read_result(folder / "request.json")
        assignment = request.get("item") or {}
        binding = request.get("question_binding")
        if request.get("role") != "development" or assignment.get("id") != target or not binding:
            return None
        report = read_result(folder / "result.json")
        candidate = report.get("detail", "").split()[:1]
        if not candidate or not re.fullmatch(r"[a-f0-9]{40}", candidate[0]):
            return None
        action = "publish_worker_question"
        try:
            # Reserve time to persist an uncertain write before the outer recovery deadline.
            timeout = self.config.get("scheduling", {}).get("unblock_timeout", 3600)
            async with asyncio.timeout(min(timeout / 2, self.config.get("access_timeout", 120))):
                async with provider_lock(self.config["state"], target):
                    result = await configured_provider(self.config).count(
                        {
                            "action": action,
                            "item_id": target,
                            "branch": assignment["branch"],
                            "candidate": candidate[0],
                            **binding,
                        },
                        action,
                        command=command,
                    )
        except (OSError, RuntimeError, ValueError, TimeoutError) as exc:
            if "Unsupported recovery operation" in str(exc):
                return None
            return {
                "status": "failed",
                "retry_question": True,
                "detail": str(exc) or "Publishing the saved developer question timed out.",
            }
        if result.get("unverified"):
            return None
        return {"status": "success", "recovery_state": result["state"], "detail": result["detail"]}

    async def reconcile(self, target, evidence):
        question = await self.committed_question(target, evidence)
        if question is not None:
            return question
        settings = self.config.get("work_item_provider") or {}
        if settings.get("type") == "file" and settings.get("recovery_command"):
            result = await self.reconcile_file(target, evidence, settings["recovery_command"])
            if result is not None:
                return result
        if SUBMISSION_PROTOCOL in decision_protocols(self.config):
            raise RuntimeError(
                "File reconciliation requires a current conditional recovery provider"
            )
        if evidence.startswith("completed:"):
            scope = DEPENDENCY_STATES + " Recheck only this item's named completed prerequisites."
        else:
            scope = (
                " Compare the named committed checkpoint, assigned workspace and published item. "
                "Use commit ancestry, the exact user decision, and the scope it covers. A recorded "
                "User Action Required state can be superseded by a verified newer handoff. "
                "Preserve every unanswered question for the affected work. When an independent "
                "part is already authorized, publish its specific remaining action and checkpoint "
                "revision as Ready for the preserved assignment. Keep the decision pending for "
                "the scope that needs it. If no independent scope exists, keep the item waiting."
            )
        return await self.ask(
            "reconcile",
            target_item=target,
            evidence=evidence,
            instruction=self.scheduling_instruction()
            + scope
            + " Revalidate ownership before writing. Publish only a minimal lifecycle change "
            "against the current provider page. Preserve dirty work and approvals. Do not copy "
            "historical activity blocks from the branch, infer an approval, integrate product "
            "changes, or launch work. Return the concrete outcome and next action. An unchanged "
            "observation needs no backlog note.",
        )

    async def reconcile_file(self, target, evidence, command):
        started = time.monotonic()
        assessment_seconds = 0.0
        publication_seconds = 0.0
        tracker = configured_provider(self.config)
        store = DispatchReceipts(self.config["state"])
        previous = store.reconciliation_watches().get(target, {})
        if evidence.startswith("snapshot:") and previous:
            evidence = previous["evidence"]
        binding = {"evidence": evidence}
        request = {"action": "observe_recovery", "item_id": target, "reconciliation": binding}
        observation = await tracker.count(request, "observe_recovery", command=command)
        observation_seconds = time.monotonic() - started
        snapshot = observation.get("reconciliation")
        if snapshot is None:
            return None  # Older providers still implement the original agent contract.
        fingerprint = snapshot["fingerprint"]
        same = previous.get("fingerprint") == fingerprint and previous["evidence"] == evidence
        if same and previous.get("outcome"):
            return previous["outcome"]
        watch = {
            "fingerprint": fingerprint,
            "evidence": evidence,
            "attempts": previous["attempts"] if same else 0,
            "hold": False,
            "generation": previous["generation"] if same else uuid.uuid4().hex,
        }

        def settle(detail, *, hold=False, status="success"):
            outcome = {"status": status, "detail": detail}
            store.watch_reconciliation(target, {**watch, "hold": hold, "outcome": outcome})
            self.emit(
                "reconciliation_settled",
                item=target,
                detail=detail,
                fingerprint=watch["fingerprint"],
                observation_seconds=observation_seconds,
                assessment_seconds=assessment_seconds,
                publication_seconds=publication_seconds,
                elapsed_seconds=time.monotonic() - started,
            )
            return outcome

        facts = snapshot["facts"]
        if previous.get("proposal") and previous["evidence"] == evidence:
            # The writer may have committed just before a process or controller failure.
            retained = previous.get("confirmation")
            malformed = "confirmation" in previous and (
                not isinstance(retained, dict) or set(retained) not in (set(), {"expected_answer"})
            )
            if malformed or (
                "confirmation" not in previous
                and previous["proposal"] == {"next_status": "Ready", "work_item_update": None}
            ):
                return settle(
                    "The older pending Ready handoff has no retained confirmation binding. "
                    "Reconcile its original assignment evidence before retrying.",
                    hold=True,
                )
            proposal = previous["proposal"]
            readback_request = {**request, "expected_proposal": proposal, **(retained or {})}
            readback = await tracker.count(readback_request, "observe_recovery", command=command)
            if not retained and readback.get("handoff_confirmed") is True:
                watch["fingerprint"] = readback["reconciliation"]["fingerprint"]
                return settle(f"Confirmed the published {readback['state']} handoff for {target}.")
            if retained:
                revision = previous.get("primary_revision")
                answer = retained["expected_answer"]
                watch.update(proposal=proposal, confirmation=retained, primary_revision=revision)
                if revision and readback["revision"] == revision and readback["state"] == "Ready":
                    if readback.get("handoff_confirmed") is not True:
                        if await self.resume_interrupted_answer(
                            tracker, command, request, observation, revision, answer
                        ):
                            readback = await tracker.count(
                                readback_request, "observe_recovery", command=command
                            )
                        elif not observation.get(
                            "interrupted_answer_copy"
                        ) and self.matches_saved_answer(request, observation, revision, answer):
                            async with provider_lock(self.config["state"], target):
                                await tracker.count(
                                    {
                                        "action": "apply_recovery",
                                        "item_id": target,
                                        "revision": revision,
                                        "reconciliation": {**binding, "fingerprint": fingerprint},
                                        "proposal": proposal,
                                        "answered_assignment": answer,
                                    },
                                    "apply_recovery",
                                    command=command,
                                )
                            readback = await tracker.count(
                                readback_request, "observe_recovery", command=command
                            )
                    if (
                        readback.get("handoff_confirmed") is True
                        and readback["state"] == "Ready"
                        and readback["revision"] == revision
                    ):
                        watch["fingerprint"] = readback["reconciliation"]["fingerprint"]
                        return settle(f"Confirmed the published Ready handoff for {target}.")
                return settle(
                    "The published assignment answer could not be confirmed against its "
                    "retained binding. Reconcile the original assignment evidence before retrying.",
                    hold=True,
                )
        if observation.get("answer_copy_conflict") or observation.get("interrupted_answer_copy"):
            return settle(
                "The worker answer journal requires its original saved publication binding.",
                hold=True,
            )
        if snapshot["detail"]:
            return settle(
                snapshot["detail"],
                hold=True,
                status=(
                    "user_action_required"
                    if facts["state"] == "User Action Required"
                    else "success"
                ),
            )
        gate = facts.get("followups")
        if (
            gate
            and "in_parent" not in gate
            and not facts["unfinished"]
            and not facts["diagnostics"]
            and not facts.get("issue")
            and (not facts.get("question") or facts["question"]["resolved"])
        ):
            if gate.get("conflict"):
                return settle(gate["conflict"], hold=True)
            proposal = {
                "next_status": "Ready",
                "work_item_update": {
                    "instructions": "Resume the original item from its saved evidence and complete its remaining checks. "
                    "The team backlog holds the independent follow-ups for harness dispatch."
                },
            }
        elif (
            facts["state"] in {"Ready", "Blocked"}
            and facts["unfinished"]
            and not facts["diagnostics"]
        ):
            proposal = {"next_status": "Queued", "work_item_update": None}
        elif (
            facts["state"] == "Ready"
            and observation.get("answered_assignment")
            and not facts.get("issue")
            and not facts["diagnostics"]
            and (not facts.get("question") or facts["question"].get("resolved") is True)
        ):
            proposal = {"next_status": "Ready", "work_item_update": None}
        else:
            if watch["attempts"] >= 2:
                return settle(
                    "Assessment could not finish twice. Inspect the saved assignment "
                    "before requesting another attempt.",
                    hold=True,
                )
            watch["attempts"] += 1
            store.watch_reconciliation(target, watch)
            assessment_started = time.monotonic()
            try:
                proposal = await self.ask(
                    "assess_reconciliation",
                    target_item=target,
                    observation=snapshot,
                    evidence=evidence,
                    instruction="Which independently authorized lifecycle step follows from this evidence? "
                    "For Keep, return the specific next action in work_item_update.instructions. "
                    "Preserve decisions, ownership and dirty work.",
                )
            except (CodexDeferred, CodexUsageLimit):
                store.watch_reconciliation(target, previous if same else {**watch, "attempts": 0})
                raise
            assessment_seconds = time.monotonic() - assessment_started
            if proposal.get("next_status") == "Keep":
                next_action = retained_next_action(proposal)
                current = await tracker.count(request, "observe_recovery", command=command)
                if current["reconciliation"]["fingerprint"] != fingerprint:
                    raise RuntimeError("Reconciliation evidence changed during assessment")
                return settle(next_action, hold=facts["state"] != "Ready")
            validate_assessment(proposal)
        publication_started = time.monotonic()
        confirmation = (
            {"expected_answer": observation["answered_assignment"]}
            if "answered_assignment" in observation and proposal["next_status"] == "Ready"
            else {}
        )
        store.watch_reconciliation(
            target,
            {
                **watch,
                "proposal": proposal,
                "confirmation": confirmation,
                "primary_revision": observation["revision"],
                "hold": bool(confirmation),
            },
        )
        async with provider_lock(self.config["state"], target):
            if observation.get("answered_assignment") and self.worker_ownership(item=target):
                raise RuntimeError("The assigned worker still owns this question")
            result = await tracker.count(
                {
                    "action": "apply_recovery",
                    "item_id": target,
                    "revision": observation["revision"],
                    "reconciliation": {**binding, "fingerprint": fingerprint},
                    "proposal": proposal,
                    **(
                        {"answered_assignment": observation["answered_assignment"]}
                        if confirmation
                        else {}
                    ),
                },
                "apply_recovery",
                command=command,
            )
        if result.get("stale"):
            current = await tracker.count(request, "observe_recovery", command=command)
            if current["reconciliation"]["fingerprint"] == fingerprint:
                return settle(result["detail"], hold=True)
            raise RuntimeError(result["detail"])
        outcome = self.recovery_result(observation, proposal, result)
        current = await tracker.count(
            {**request, "expected_proposal": proposal, **confirmation},
            "observe_recovery",
            command=command,
        )
        if current.get("handoff_confirmed") is not True or (
            confirmation and current["revision"] != observation["revision"]
        ):
            raise RuntimeError("Reconciliation publication has no confirmed handoff")
        publication_seconds = time.monotonic() - publication_started
        watch["fingerprint"] = current["reconciliation"]["fingerprint"]
        return settle(outcome["detail"], status=outcome["status"])

    async def status(self, item):
        return (
            await self.ask(
                "status",
                item=item.__dict__,
                cwd=item.worktree if Path(item.worktree).is_dir() else None,
                instruction="Read the authoritative item. Return its published handoff or closure first. "
                "If it has no handoff, check the assigned workspace to determine whether the assignment was running. "
                "Never treat a branch-only proposal as a published handoff.",
            )
        )["status"]

    async def failure(self, item, reason):
        result = await self.ask("failure", item=item.__dict__, reason=reason, cwd=item.worktree)
        return result["transient"]

    async def assess_assignment_failure(self, item, reason):
        command = self.failure_question_command()
        candidate = branch_revision(item)
        provider = configured_provider(self.config)
        observed = await provider.count(
            {"action": "observe_recovery", "item_id": item.id},
            "observe_recovery",
            command=command,
        )
        if observed["state"] not in {"Ready", "Starting", "Running"}:
            return None
        if not candidate:
            raise ValueError("Cannot observe the failed assignment branch")
        assessment = await self.ask(
            "assess_failure",
            item=item.__dict__,
            reason=reason,
            observation=observed,
        )
        return {
            "action": "record_assignment_failure",
            "item_id": item.id,
            "revision": observed["revision"],
            "branch": item.branch,
            "candidate": candidate,
            "worktree": os.path.realpath(item.worktree),
            "reason": reason,
            "transient": assessment["transient"],
        }

    async def assignment_failure_request(self, packet):
        return await configured_provider(self.config).count(
            packet,
            packet["action"],
            command=self.failure_question_command(),
        )

    def failure_question_command(self):
        settings = self.config.get("work_item_provider") or {}
        if settings.get("type") == "file":
            return settings.get("recovery_command")
        return None

    async def observe_failure(self, item):
        command = self.failure_question_command()
        if not command:
            return None
        candidate = branch_revision(item)
        observation = await configured_provider(self.config).count(
            {"action": "observe_recovery", "item_id": item.id},
            "observe_recovery",
            command=command,
        )
        return {"candidate": candidate, "revision": observation["revision"]}

    async def publish_failure_question(self, item, reason, command, binding):
        provider = configured_provider(self.config)
        observed = await provider.count(
            {"action": "observe_recovery", "item_id": item.id},
            "observe_recovery",
            command=command,
        )
        proposal = None
        if (
            observed["revision"] == binding["revision"]
            and observed["state"] in {"Ready", "Starting", "Running"}
            and binding["candidate"]
            and branch_revision(item) == binding["candidate"]
        ):
            proposal = await self.ask(
                "assess_failure_question",
                item=item.__dict__,
                reason=reason,
                observation=observed,
            )
        action = "publish_failure_question"
        result = await provider.count(
            {
                "action": action,
                "item_id": item.id,
                "branch": item.branch,
                "worktree": os.path.realpath(item.worktree),
                **binding,
                "reason": reason,
                "proposal": proposal,
            },
            action,
            command=command,
        )
        if result.get("stale") is True:
            return {"status": "superseded", "detail": result["detail"]}
        if result["state"] != "User Action Required":
            raise ValueError("The tracker has not confirmed an open failure question")
        return {"status": "user_action_required", "detail": result["detail"]}

    async def escalate(self, item, reason, *, binding=None, replay=False):
        command = self.failure_question_command()
        if command:
            if binding is None and replay:
                raise ValueError("Saved failure has no original tracker observation")
            original = binding if binding is not None else await self.observe_failure(item)
            return await self.publish_failure_question(item, reason, command, original)
        result = await self.ask(
            "escalate",
            item=item.__dict__,
            reason=reason,
            instruction=self.scheduling_instruction()
            + " Read the authoritative item, its assignment and any prior question or answer "
            "before writing. This development attempt ended. Publish User Action Required on "
            "the authoritative tracker with its failure, attempts and one specific actionable "
            "question about the next direction. Preserve the candidate, workspace and decisions. "
            "Use the provider's conditional transaction and verify committed readback. Return "
            "status user_action_required with the published question as detail. Reuse an "
            "existing question for this failure. A newer decision, assignment or disposition "
            "supersedes this request: verify it and return superseded with that detail. Never "
            "deprioritize work because it failed. An unconfirmed write is an error.",
        )

        if result["status"] == "user_action_required":
            expected = {"next_status": "User Action Required", "work_item_update": None}
            command = (self.config.get("work_item_provider") or {}).get("recovery_command")
            if command:
                current = await configured_provider(self.config).count(
                    {
                        "action": "observe_recovery",
                        "item_id": item.id,
                        "expected_proposal": expected,
                    },
                    "observe_recovery",
                    command=command,
                )
            else:
                current = await self.read_recovery(item.id, expected=expected)
            if (
                current["state"] != "User Action Required"
                or current.get("handoff_confirmed") is not True
            ):
                raise ValueError("The tracker has not confirmed an open question for this item")
        return result

    async def hold(self, item, reason, authority):
        settings = self.config.get("work_item_provider") or {}
        if settings.get("type") == "file":
            raise ValueError(
                "File holds require the saved human submission and its assessed revision"
            )
        await self.ask(
            "hold", item=item.__dict__, reason=reason, authority=authority, cwd=item.worktree
        )

    async def epic_complete(self, epic):
        return (await self.ask("epic_complete", epic=epic))["complete"] is True

    async def deliver(self, item, interrupted, *, retry_admission=None):
        verified_resume = isinstance(interrupted, (Checkpoint, RegisteredResume))
        compact = self.config.get("compact_development", False) and (
            not interrupted or verified_resume
        )
        if compact:
            guide = Path(__file__).with_name("development-outcomes.md").resolve()
            instruction = (
                self.scheduling_instruction()
                + " Use the supplied item, branch and workspace. Read the current item, decisions and "
                "any recovery plan. Reuse the admission facts while they match; inspect the named paths "
                "and focused checks first. Load applicable guidance once. Record Running, fix the item "
                "and verify its acceptance criteria. Record results and discovered defects through "
                "the provider. Fix blocking defects. Publish file-item changes with the delivery merge; "
                "leave integration to the merge agent. Report success or failed with transience. "
                "For waiting on an unfinished valid prerequisite or blocked on a concrete obstacle, "
                "publish a lifecycle-only checkpoint on the authoritative branch and verify readback. "
                f"For a human decision read the Human decision section of {guide}."
            )
            if self.config.get("evidence_dispatch"):
                instruction += f" For a checkpoint or early follow-up publication, read that section of {guide}."
            if verified_resume:
                instruction += (
                    " Honor the exact recorded human decisions and their conditions. "
                    "Execute any recorded recovery plan and its success check. Record the attempted "
                    "action and observed result on the work item, including failure."
                )
        else:
            instruction = (
                self.scheduling_instruction()
                + DEPENDENCY_STATES
                + " Read this workspace's current work item and recorded human decisions before starting; "
                "honor the exact recorded answer/approval and do not re-raise a resolved question. "
                "Mark this work item running when starting, deliver it, and update its status and "
                "delivery information directly. Leave integration to the merge agent. "
                "If this item has a recovery plan, carry out its instructions and success check. "
                "Record the action actually tried and its observed outcome on the work item before "
                "handing it back, including a failed attempt. "
                "Record questions/actions in the item and set User Action required when needed. "
                "Record discovered defects through the provider in the current worktree; "
                "the development agent fixes blocking defects before continuing. "
                "Publish filesystem work item changes with the delivery merge. "
                "Report success, failed (with transient boolean), user_action_required, waiting, or blocked. "
                "For waiting or blocked, publish a lifecycle-only checkpoint through the provider "
                "on the authoritative branch without merging unfinished product changes; verify "
                "readback before reporting that outcome. Those outcomes release the worker without "
                "automatic retries or Holding. The dependency/recovery passes handle them later."
            )
            if self.config.get("evidence_dispatch"):
                instruction += (
                    " If a verified part is complete and authorized independent work remains, commit "
                    "the product or evidence and the precise remaining action on this assigned branch. "
                    "Return checkpoint with detail formatted as the full HEAD commit, a space, and the "
                    "next action. Supply a compact handoff with completed findings, outstanding rows, committed "
                    "evidence paths and stable outcome IDs, maximum 16 per list and 8 KiB total. "
                    "Every entry must be nonempty, single-line and at most 480 characters. "
                    "Both handoff.evidence entries and each outcome.evidence must be one literal "
                    "repository-relative path to a regular file committed at the checkpoint revision, "
                    "not explanatory prose, a URL, a commit ID or a blank placeholder. Put explanations "
                    "in completed/remaining or the referenced file. Use empty lists when there are no "
                    "entries. Omit an unverified outcome rather than inventing evidence. "
                    "Record each independent finding with its evidence and linked work item. The harness dispatches it. "
                    "When branch-only follow-ups need early publication and that alone blocks the item, "
                    "record a Follow-up publication section in its Blocked handoff with fenced JSON "
                    "{version:1,branch,commit,publish:[{id,path}]}. Preserve explicit dependencies and decisions. "
                    "Use null when unavailable. Only report outcomes you checked. A repeated review note is not progress. Ask for user input only for "
                    "the scope that actually needs a decision; continue independent authorized work."
                )
        if isinstance(interrupted, Checkpoint):
            instruction += (
                f" Continue the accepted checkpoint {interrupted.revision} in this same "
                f"workspace. Revalidate current decisions and execute its remaining step: "
                f"{interrupted.next_action}. Start from the supplied evidence and inspect only the relevant "
                "changed files, log ranges and required guidance. Reuse a review only after comparing "
                "the reviewed inputs and review requirements with the current ones. Keep required UI checks."
            )
        elif isinstance(interrupted, RegisteredResume):
            instruction += (
                f" Resume the registered assignment published at {interrupted.primary_locator} "
                f"for exact Ready revision {interrupted.ready_revision}. Continue the verified "
                f"checkpoint {interrupted.checkpoint_tip} and item path "
                f"{interrupted.checkpoint_path} in this same workspace and branch. Preserve all "
                "dirty work exactly. Preserve every outstanding decision, prerequisite, review, "
                "approval, integration, and delivery gates. Revalidate each gate before acting. "
                "A branch-side Running record is historical assignment information, not runtime "
                "liveness. Do not discard or restart the registered work as interrupted work."
            )
        elif interrupted:
            instruction += (
                " This work was previously started but interrupted. Evaluate the existing "
                "work and item state first, in this same worktree and branch. Resume if "
                "possible; otherwise discard only the interrupted attempt's work, preserve "
                "unrelated changes, and start over."
            )
        detail = self.preparation_details.pop(item, None)
        binding = await asyncio.to_thread(self.question_binding, item)
        if binding and not compact:
            instruction += (
                " If a user decision is needed, commit the question, its context and choices on "
                "this branch under backlog/user-action-required/<item-id>.md. Use a User Action "
                "Required section with Question for User, How to answer and Resolution headings. "
                "List choices beneath the question and record Pending under Resolution. "
                "Return user_action_required with detail starting with the full "
                "40-character candidate commit. The harness publishes the question to the main backlog."
            )
        retry_payload = {}
        if retry_admission is not None:
            packet, admit = retry_admission
            # Check again at concrete launch after asynchronous request preparation.
            if not await admit():
                return None
            retry_payload["assignment_retry"] = packet
        return await self.start(
            "development",
            {
                "item": item.__dict__,
                **binding,
                **retry_payload,
                **({"compact_development": True} if compact else {}),
                **({"access_assessment": detail} if compact and detail else {}),
                **(
                    {"checkpoint_handoff": interrupted.handoff}
                    if isinstance(interrupted, Checkpoint) and interrupted.handoff
                    else {}
                ),
                **(
                    {"registered_resume": asdict(interrupted)}
                    if isinstance(interrupted, RegisteredResume)
                    else {}
                ),
                "instruction": instruction,
                **({"allow_checkpoint": True} if self.config.get("evidence_dispatch") else {}),
            },
            item.worktree,
        )

    async def integrate(self, target=None, evidence=None, excluded=None):
        delivery_readback = (
            " For each work item explicitly delivered by the same accepted packet, verify its "
            "scope, required checks and exact landed artifacts on the configured target. "
            "Reconcile a stale open record only when those checks prove its complete delivery. "
            "Preserve unresolved scope, decision gates and active ownership. A named defect "
            "record alone is insufficient. Report each disposition in the delivery result."
        )
        if self.config.get("work_item_provider", {}).get("delivery_action_command"):
            delivery_readback += (
                " After verified delivery, publish the versioned Awaiting acceptance "
                "record with its delivery binding in the active queue. Only an explicit human "
                "acceptance archives it as Completed. Preserve earlier delivery and decision "
                "cycles. Historical archived Completed records retain their original state."
            )
        if target is not None:
            runtime_evidence = {"state_directory": str(Path(self.config["state"]).resolve())}
            # Invocation IDs are local identities; arbitrary provider evidence is not a path.
            if isinstance(evidence, str) and re.fullmatch(r"[0-9a-f]{32}", evidence):
                folder = Path(self.config["state"]) / evidence
                runtime_evidence["invocation_files"] = {
                    name: str((folder / name).resolve())
                    for name in ("request.json", "result.json", "output.log")
                    if (folder / name).is_file()
                }
            return await self.start(
                "merge",
                {
                    "target_item": target,
                    "evidence": evidence,
                    "runtime_evidence": runtime_evidence,
                    "instruction": self.scheduling_instruction()
                    + " Use the supplied runtime_evidence paths to locate this execution without "
                    "searching unrelated runtime directories. These are locators, not acceptance "
                    "proof; verify the saved request identifies this item and the result binds "
                    "the candidate before reusing it. Read request/result first and only relevant "
                    "messages from output.log when needed. Verify this item's handoff and current "
                    "assignment. Integrate only its "
                    "committed candidate after required review and approval. Obtain any missing independent review before integration. Pin the revision and verify the "
                    "combined result against the current target. Preserve other attempts and "
                    "dirty work. Publish completion through the project provider only after "
                    "successful delivery. Reconcile only its direct dependents under the "
                    "project's accepted lifecycle. An unchanged gate needs no activity note."
                    + delivery_readback,
                },
            )
        return await self.start(
            "merge",
            {
                **({"excluded": excluded} if excluded else {}),
                "instruction": self.scheduling_instruction()
                + " Skip excluded items in every integration and lifecycle operation. Revalidate ownership and the complete handoff before publication. "
                + DEPENDENCY_STATES
                + " Check for work ready to integrate using the project's convention (approved PR, "
                "work item status and branch, or configured equivalent). For each eligible item, "
                "prepare integration against the latest target, run required tests on the combined "
                "result, and merge only if tests pass. Integrate only committed candidates; do not "
                "treat an uncommitted running-worktree status as ready. Pin the candidate before "
                "testing. Update the work item and report the outcome. "
                "Reconcile conflicting status/delivery information from separate attempts even "
                "when Git merges cleanly. After publishing each verified delivery, recheck its "
                "Waiting dependents and promote those now eligible to Ready. Also reconcile "
                "dependency states across the configured active queues on every pass, even "
                "when nothing can be merged or the Ready count is zero, to recover missed "
                "completion updates after restart. Do not stop this reconciliation because "
                "an unrelated merge failed. Re-read current assignments before lifecycle "
                "writes and skip actively owned items. Report incomplete publication or "
                "unresolved dependency problems explicitly." + delivery_readback,
            },
        )
