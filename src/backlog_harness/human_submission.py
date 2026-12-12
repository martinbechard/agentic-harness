"""Durable save and read-only assessment for configured file-provider submissions.

Legacy writers still require the coordinator gate around each provider operation.
The read-only assessment owns only its job lock. Its child inherits that lock so
another process cannot mistake a dead parent for permission to launch a duplicate.
"""

import asyncio
import fcntl
import json
import os
import re
import tempfile
from contextlib import contextmanager
from pathlib import Path

from .decision import assess_saved, validate_assessment
from .process import read_result
from .provider_lock import (
    SUBMISSION_PROTOCOL as PROTOCOL,
)
from .provider_lock import (
    CoordinationUnavailable,
    provider_lock,
    require_coordinator,
)
from .work_item_provider import configured_provider


def atomic_json(path, value):
    # Both submission state and SDK evidence contain the original user input.
    fd, name = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)
    descriptor = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


class SubmissionRejected(ValueError):
    """The provider confirmed that no write was attempted."""


class SubmissionBusy(BlockingIOError):
    """Another process owns this submission job."""


@contextmanager
def ownership(folder):
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    # Also protect journals created by older releases on the next owned access.
    descriptor = os.open(folder, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fchmod(descriptor, 0o700)
    finally:
        os.close(descriptor)
    with (folder / "submission.lock").open("a") as handle:
        # Busy means the existing owner or its inherited child is still running.
        # Do not wait in a second submission or launch another assessment.
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise SubmissionBusy("This submission is already being processed.") from error
        try:
            yield handle.fileno()
        finally:
            # Closing our descriptor preserves an inherited child's ownership.
            # LOCK_UN would instead release the shared open-file-description lock.
            pass


def state_for(folder, request):
    path = folder / "submission-state.json"
    if path.exists():
        state = json.loads(path.read_text())
        if state.get("request") != request or state.get("protocol") != PROTOCOL:
            raise ValueError("Saved submission identity changed")
        return state
    return {"protocol": PROTOCOL, "request": request, "attempts": [], "result": None}


def failed(path, state, error):
    if not state.get("result") or state["result"].get("persisted") is not True:
        raise error
    state["failure"] = {"type": type(error).__name__, "detail": str(error)}
    state["result"] = {
        **state["result"],
        "status": "saved",
        "processing": "failed",
        "detail": "Your input is saved. Background processing failed; retry this saved job.",
    }
    atomic_json(path, state)
    return state["result"]


def validate_result(result, request):
    fields = {
        "protocol",
        "decision_id",
        "item_id",
        "persisted",
        "status",
        "resolution",
        "state",
        "revision",
        "workspace",
        "locator",
        "detail",
        "processing",
    }
    if (
        not isinstance(result, dict)
        or set(result) != fields
        or any(not isinstance(result[key], str) for key in fields - {"persisted"})
        or result["protocol"] != PROTOCOL
        or result["persisted"] is not True
        or any(result[key] != request[key] for key in ("decision_id", "item_id", "workspace"))
        or any(not result[key].strip() for key in ("state", "revision", "locator", "detail"))
    ):
        raise ValueError("Provider did not confirm the exact saved input")
    processed = result["status"] in {"applied", "already_applied"}
    expected = {
        "answer": "answered",
        "allow": "approved",
        "cancel": "cancelled",
        "retry_blocked": "retry_requested",
    }[request["decision"]["kind"]]
    if processed:
        if result["processing"] != "processed" or result["resolution"] not in {"none", expected}:
            raise ValueError("Invalid processed submission outcome")
        if result["resolution"] == "none" and result["state"] != "User Action Required":
            raise ValueError("An insufficient answer must preserve the pending question")
    elif (
        result["status"] != "saved"
        or result["resolution"] != "none"
        or result["processing"] not in {"pending_assessment", "publication_pending"}
    ):
        raise ValueError("Invalid saved submission acknowledgment")
    return result


async def provider_operation(config, request, phase, proposal=None):
    provider = configured_provider(config)
    command = getattr(provider, "human_submission_command", None)
    if not command:
        raise ValueError("The deterministic submission command is not configured")
    # This is deliberately retained until all legacy authoritative writers are
    # converted. These functions cannot yet promise the HTTP latency target.
    async with provider_lock(config["state"]):
        require_coordinator(config, PROTOCOL)
        result = await provider.count(
            {
                "action": "human_submission",
                "phase": phase,
                "submission": request,
                **({"proposal": proposal} if phase in {"publish", "reconcile"} else {}),
            },
            "human_submission",
            command=command,
        )
    if (
        phase == "save"
        and isinstance(result, dict)
        and set(result) == {"protocol", "rejection"}
        and result["protocol"] == PROTOCOL
        and isinstance(result["rejection"], str)
        and result["rejection"]
    ):
        raise SubmissionRejected(result["rejection"])
    if phase == "reconcile":
        if (
            isinstance(result, dict)
            and set(result) == {"publication", "result"}
            and result["publication"] == "committed"
        ):
            validate_result(result["result"], request)
            if result["result"]["processing"] == "processed":
                return result
        if (
            isinstance(result, dict)
            and set(result) == {"publication", "evidence"}
            and result["publication"] == "not_published"
        ):
            validate_evidence(result["evidence"], request)
            return result
        raise ValueError("Provider did not confirm the prior proposal publication")
    if phase != "assessment":
        return validate_result(result, request)
    return validate_evidence(result, request)


def validate_evidence(result, request):
    if (
        not isinstance(result, dict)
        or set(result) != {"protocol", "request", "revision", "locator", "state", "source"}
        or result["protocol"] != PROTOCOL
        or result["request"] != request
        or any(
            not isinstance(result[key], str) or not result[key].strip()
            for key in ("revision", "locator", "state", "source")
        )
    ):
        raise ValueError("Invalid committed assessment evidence")
    return result


async def save(config, request, folder):
    """Acknowledge only committed readback; never assess within this call."""
    folder = Path(folder)
    with ownership(folder):
        state = state_for(folder, request)
        try:
            require_coordinator(config, PROTOCOL)
            atomic_json(folder / "submission-state.json", state)
            result = await provider_operation(config, request, "save")
        except (OSError, ValueError, RuntimeError) as error:
            return failed(folder / "submission-state.json", state, error)
        state["result"] = result
        atomic_json(folder / "submission-state.json", state)
        return result


async def process(agents, request, folder, *, require_saved=False):
    """Resume the same saved job and proposal after interruption or failure."""
    folder = Path(folder)
    with ownership(folder) as descriptor:
        state = state_for(folder, request)
        path = folder / "submission-state.json"
        # Preserve the intent so an explicit processing call can recover a
        # provider commit interrupted before its receipt reaches this process.
        if not require_saved:
            require_coordinator(agents.config, PROTOCOL)
            atomic_json(path, state)
        # Committed outcome wins over stale local failure or attempt evidence.
        try:
            phase = "recover_save" if require_saved else "save"
            result = await provider_operation(agents.config, request, phase)
        except (OSError, ValueError, RuntimeError) as error:
            return failed(path, state, error)
        state["result"] = result
        atomic_json(path, state)
        if result["processing"] == "processed":
            return result
        try:
            proposal = state.get("proposal")
            if result["processing"] == "publication_pending" and proposal is None:
                return result
            if proposal is not None:
                reconciled = await provider_operation(agents.config, request, "reconcile", proposal)
                if reconciled["publication"] == "committed":
                    state["result"] = reconciled["result"]
                    state.pop("failure", None)
                    atomic_json(path, state)
                    return state["result"]
                if reconciled["evidence"]["revision"] != proposal["revision"]:
                    if result["processing"] == "publication_pending":
                        return result
                    state.setdefault("retired_proposals", []).append(
                        {"proposal": proposal, "reconciliation": reconciled}
                    )
                    state.pop("proposal")
                    proposal = None
                    atomic_json(path, state)
            if proposal is None:
                evidence = await provider_operation(agents.config, request, "assessment")
                attempts = state["attempts"]
                last = attempts[-1] if attempts else None
                if last and last.get("invocation") and last.get("launch") != "failed_before_start":
                    if not re.fullmatch(r"[a-f0-9]{32}", last["invocation"]):
                        raise ValueError("Invalid saved assessment invocation")
                    runtime = Path(agents.config["state"]) / last["invocation"]
                    invocation = json.loads((runtime / "request.json").read_text())
                    if (
                        not isinstance(invocation, dict)
                        or invocation.get("action") != "assess_decision"
                        or invocation.get("evidence") != last["evidence"]
                    ):
                        raise ValueError("Interrupted assessment binding changed")
                    # A free lock proves only the immediate wrapper exited. The
                    # SDK turn may survive it. A missing result is uncertain, not
                    # permission to launch another assessment.
                    if (runtime / "result.json").exists():
                        recovered = validate_assessment(
                            read_result(runtime / "result.json"), last["evidence"]
                        )
                        if last["evidence"] == evidence:
                            proposal = recovered
                    else:
                        refused = runtime / "backend-not-started"
                        if refused.exists():
                            last["launch"] = "failed_before_start"
                            last["launch_error"] = {
                                "type": "SpendingDeferred",
                                "detail": refused.read_text()[:4000],
                            }
                            atomic_json(path, state)
                        elif not (runtime / "sdk-execution.json").exists():
                            raise RuntimeError(
                                "Prior assessment termination is unconfirmed; reconcile its runtime before retry"
                            )
                        else:
                            from .codex import reconcile_assessment

                            observed = await reconcile_assessment(
                                runtime,
                                invocation,
                                agents.config["project"],
                                access=agents.config["access"],
                            )
                            last.setdefault("runtime_observations", []).append(observed)
                            atomic_json(path, state)
                            if observed["status"] == "completed":
                                recovered = validate_assessment(
                                    observed["result"], last["evidence"]
                                )
                                if last["evidence"] == evidence:
                                    proposal = recovered
                if proposal is None:
                    attempt = {"evidence": evidence, "invocation": None, "launch": "prepared"}
                    attempts.append(attempt)
                    atomic_json(path, state)

                    def before_spawn(invocation, payload):
                        if (
                            payload.get("action") != "assess_decision"
                            or payload.get("evidence") != evidence
                        ):
                            raise ValueError("Unexpected submission child")
                        attempt["invocation"] = invocation
                        atomic_json(path, state)

                        def launch_failed(error):
                            attempt["launch"] = "failed_before_start"
                            attempt["launch_error"] = {
                                "type": type(error).__name__,
                                "detail": str(error),
                            }
                            atomic_json(path, state)

                        return launch_failed

                    proposal = await assess_saved(
                        agents, evidence, ownership=(descriptor, before_spawn)
                    )
                state["proposal"] = proposal
                atomic_json(path, state)
            # Retain this exact proposal through an uncertain publication. A
            # rejected stale proposal needs explicit reconciliation, not a silent
            # new assessment over a possibly unfinished publication journal.
            result = await provider_operation(agents.config, request, "publish", proposal)
            state["result"] = result
            state.pop("failure", None)
            atomic_json(path, state)
            return result
        except (OSError, ValueError, RuntimeError) as error:
            return failed(path, state, error)


async def submit(agents, request, phase=None):
    """Route both staged and single-call decisions through the saved provider job."""
    config = agents.config
    folder = Path(config["state"]) / "human-submissions" / request["decision_id"]
    path = folder / "submission-state.json"
    missing_save = False
    try:
        async with asyncio.timeout(config.get("decision_timeout", 120)):
            if phase == "save":
                return await save(config, request, folder)
            if phase == "process" and not path.exists():
                missing_save = True
                raise CoordinationUnavailable("Save this submission before requesting processing")
            return await process(agents, request, folder, require_saved=phase == "process")
    except (OSError, ValueError, RuntimeError) as error:
        busy = isinstance(error, SubmissionBusy)
        try:
            receipt = state_for(folder, request)["result"]
        except (OSError, ValueError, KeyError):
            receipt = None
        if receipt and receipt.get("persisted") is True:
            if receipt["processing"] == "processed":
                return receipt
            if busy and phase == "save":
                return receipt
            return {
                **receipt,
                "processing": "in_progress" if busy else "failed",
                "detail": str(error)
                if busy
                else "Your input is saved. Processing could not be confirmed. Retry the same job.",
            }
        rejected = (
            missing_save
            or isinstance(error, SubmissionRejected)
            or (isinstance(error, CoordinationUnavailable) and not path.exists())
        )
        return {
            "protocol": PROTOCOL,
            "decision_id": request["decision_id"],
            "item_id": request["item_id"],
            "persisted": False if rejected else None,
            "status": "rejected" if rejected else "unknown",
            "resolution": "none",
            "state": "",
            "revision": "",
            "workspace": request["workspace"],
            "locator": request["observed"]["locator"],
            "detail": str(error)
            or "The submission timed out. Retry the identical saved operation.",
            "processing": "in_progress" if busy else "unknown",
        }
