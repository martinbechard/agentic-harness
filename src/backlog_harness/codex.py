"""Codex Python SDK implementation of the harness agent adapter."""

import argparse
import asyncio
import hashlib
import json
import os
import time
from pathlib import Path

from openai_codex import ApprovalMode, Codex, CodexConfig, CodexError, Sandbox
from openai_codex.async_client import AsyncCodexClient
from openai_codex.types import ReasoningEffort

from .adapter import drafts_item_decision, execute, routine_backlog_scan
from .codex_circuit import QUOTA_EXIT, CodexUsageLimit
from .desktop import PINNED_SECTION_ID, notify_archived


async def reconcile_assessment(runtime, request, cwd, *, access=()):
    """Read the exact SDK execution without resuming, interrupting or starting it."""
    path = Path(runtime) / "sdk-execution.json"
    if not path.exists():
        raise RuntimeError("Prior assessment termination is unconfirmed; no saved SDK identity")
    execution = json.loads(path.read_text())
    # Only trusted launch configuration can select an executable. The journal
    # binds that choice but must never supply a command to launch.
    parser = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    parser.add_argument("--codex-bin")
    try:
        configured, _ = parser.parse_known_args(access)
    except SystemExit as error:
        raise ValueError("Invalid configured Codex executable") from error
    codex_bin = configured.codex_bin
    if (
        not isinstance(execution, dict)
        or execution.get("schema_version") != 1
        or execution.get("codex_bin", codex_bin) != codex_bin
        or execution.get("request") != request
        or execution.get("cwd") != str(cwd)
        or execution.get("invocation") != Path(runtime).name
        or not isinstance(execution.get("input"), str)
        or execution.get("input_sha256") != hashlib.sha256(execution["input"].encode()).hexdigest()
        or not isinstance(execution.get("thread_id"), str)
        or not execution["thread_id"]
        or request.get("action") != "assess_decision"
    ):
        raise ValueError("Saved SDK assessment binding changed")
    if json.loads(execution["input"]) != request:
        raise ValueError("Saved SDK input differs from the assessment request")
    if not isinstance(execution.get("turn_id"), str) or not execution["turn_id"]:
        raise RuntimeError(
            "Prior assessment termination is unconfirmed; no saved SDK turn identity"
        )
    try:
        async with asyncio.timeout(30):
            async with AsyncCodexClient(CodexConfig(cwd=str(cwd), codex_bin=codex_bin)) as client:
                await client.initialize()
                response = await client.thread_read(execution["thread_id"], include_turns=True)
                thread = response.thread.model_dump(mode="json", by_alias=True)
    except (CodexError, EOFError, TimeoutError) as error:
        raise RuntimeError("SDK assessment observation failed; retain the saved attempt") from error
    turns = thread.get("turns", [])
    if (
        thread.get("id") != execution["thread_id"]
        or thread.get("cwd") != str(cwd)
        or thread.get("status", {}).get("type") not in {"idle", "notLoaded"}
        or len(turns) != 1
    ):
        raise RuntimeError(
            "Prior assessment termination is unconfirmed; SDK thread is active or changed"
        )
    turn = turns[0]
    messages = [item for item in turn.get("items", []) if item.get("type") == "userMessage"]
    if (
        not isinstance(turn.get("id"), str)
        or not turn["id"]
        or execution["turn_id"] != turn["id"]
        or turn.get("itemsView") != "full"
        or len(messages) != 1
        or len(messages[0].get("content", [])) != 1
        or messages[0]["content"][0].get("type") != "text"
        or messages[0]["content"][0].get("text") != execution["input"]
    ):
        raise ValueError("SDK assessment turn does not match the exact saved request")
    status = turn.get("status")
    if status not in {"completed", "failed", "interrupted"} or turn.get("completedAt") is None:
        raise RuntimeError("Prior assessment termination is unconfirmed; SDK turn is unfinished")
    result = None
    if status == "completed":
        finals = [
            item["text"]
            for item in turn["items"]
            if item.get("type") == "agentMessage" and item.get("phase") in {None, "final_answer"}
        ]
        if len(finals) != 1:
            raise ValueError("Completed SDK assessment has no unique final result")
        result = json.loads(finals[0])
    return {
        "thread_id": thread["id"],
        "turn_id": turn["id"],
        "status": status,
        "completed_at": turn["completedAt"],
        "observed_at": time.time(),
        "result": result,
    }


def show_scan_chats(project):
    path = Path(project) / ".agent-ops" / "backlog-chat-history.json"
    try:
        value = json.loads(path.read_text())
    except FileNotFoundError:
        return False
    if type(value) is not bool:
        raise ValueError("Backlog chat history preference must be boolean")
    return value


def project_thread(cwd, project):
    """Include the project and its managed worktrees, but no sibling projects."""
    return Path(cwd) == Path(project) or Path(project) / ".worktrees" in Path(cwd).parents


def completed_before(thread, project, cutoff):
    """Require a finished run and inactivity, not merely an idle runtime status."""
    turns = thread["turns"]
    # Item-scoped scans append a third title segment after the action.
    title = (thread.get("name") or "").split(" — ", 2)[:2]
    return (
        project_thread(thread["cwd"], project)
        and (thread.get("section") or {}).get("id") != PINNED_SECTION_ID
        and not (
            title in (["Backlog", "Find ready work"], ["Backlog", "Reconcile lifecycle"])
            and show_scan_chats(project)
        )
        and thread["status"]["type"] in ("idle", "notLoaded")
        and thread["updatedAt"] < cutoff
        and bool(turns)
        and turns[-1]["status"] in ("completed", "failed", "interrupted")
        and turns[-1].get("completedAt") is not None
        and turns[-1]["completedAt"] < cutoff
    )


async def archive_completed_threads(project, age, emit):
    """Archive old finished project chats through the SDK without starting a turn."""
    cutoff = time.time() - age
    emit("thread_cleanup_started", level="DEBUG", project=project, cutoff=cutoff)
    archived, failed = 0, 0
    async with AsyncCodexClient(CodexConfig(cwd=project)) as client:
        await client.initialize()
        # Finish pagination before archiving so mutations cannot shift the listing.
        candidates = []
        cursor = None
        while True:
            page = await client.thread_list(
                {
                    "archived": False,
                    "limit": 100,
                    "cursor": cursor,
                    "useStateDbOnly": True,
                }
            )
            candidates.extend(
                t.id
                for t in page.data
                if project_thread(t.cwd.root, project) and t.updated_at < cutoff
            )
            emit("thread_cleanup_page", level="DEBUG", project=project, count=len(page.data))
            cursor = page.next_cursor
            if not cursor:
                break
        for identity in candidates:
            try:
                response = await client.thread_read(identity, include_turns=True)
                thread = response.thread.model_dump(mode="json", by_alias=True)
                if not completed_before(thread, project, cutoff):
                    emit("thread_archive_skipped", level="DEBUG", thread=identity)
                    continue
                # Re-read immediately before the mutation to catch resumed chats.
                response = await client.thread_read(identity, include_turns=True)
                current = response.thread.model_dump(mode="json", by_alias=True)
                if not completed_before(current, project, cutoff) or current != thread:
                    emit("thread_archive_skipped", level="DEBUG", thread=identity)
                    continue
                emit("thread_archiving", level="DEBUG", thread=identity, project=project)
                await client.thread_archive(identity)
                archived += 1
                emit(
                    "thread_archived",
                    thread=identity,
                    project=project,
                    completed_at=current["turns"][-1]["completedAt"],
                )
            except (CodexError, OSError, ValueError, RuntimeError) as exc:
                failed += 1
                emit("thread_archive_failed", level="ERROR", thread=identity, error=str(exc))
        # Replay persisted archives, including earlier runs, so a closed app or
        # interrupted notification does not leave permanently stale sidebar rows.
        try:
            cursor, archived_threads = None, []
            while True:
                page = await client.thread_list(
                    {
                        "archived": True,
                        "limit": 100,
                        "cursor": cursor,
                        "useStateDbOnly": True,
                    }
                )
                archived_threads.extend(
                    {"id": t.id, "cwd": t.cwd.root}
                    for t in page.data
                    if project_thread(t.cwd.root, project)
                )
                cursor = page.next_cursor
                if not cursor:
                    break
            await notify_archived(archived_threads)
            emit(
                "thread_archive_ui_notifications_sent",
                level="DEBUG",
                project=project,
                count=len(archived_threads),
            )
        except (CodexError, OSError, ValueError, RuntimeError, EOFError) as exc:
            failed += 1
            emit(
                "thread_archive_ui_sync_failed",
                level="ERROR",
                project=project,
                error=str(exc),
                retry="next cleanup pass",
            )
    emit("thread_cleanup_completed", project=project, archived=archived, failed=failed)
    return failed == 0


async def cleanup_threads(config, emit, *, once=False):
    """Run immediately, then periodically; cancellation closes the SDK connection."""
    settings = config.get("thread_cleanup", {})
    if not settings.get("enabled", True):
        emit("thread_cleanup_disabled", level="DEBUG")
        return True
    while True:
        try:
            success = await archive_completed_threads(
                config["project"], settings.get("completed_age", 300), emit
            )
        except (CodexError, OSError, ValueError, RuntimeError) as exc:
            success = False
            emit("thread_cleanup_failed", level="ERROR", error=str(exc))
        if once:
            return success
        await asyncio.sleep(settings.get("interval", 60))


def thread_name(request, cwd):
    role = request.get("role")
    if role == "development":
        return f"Develop — {request['item']['id']}"
    if role == "merge":
        return f"Merge — {Path(cwd).name}"
    if role == "access":
        action = request["action"]
        label = {
            "ready": "Find ready work",
            "reconcile": "Reconcile lifecycle",
            "assess_recovery": "Assess next step",
            "assess_reconciliation": "Assess lifecycle",
            "blocked_items": "List blocked items",
            "observe_recovery": "Read recovery status",
            "apply_recovery": "Publish recovery decision",
            "unblock": "Reassess blocker",
            "blocked_count": "Count blocked work",
            "status": "Check status",
            "failure": "Record failure",
            "assess_failure": "Assess retry eligibility",
            "hold": "Hold item",
            "escalate": "Request user action",
            "decision": "Process decision",
            "assess_decision": "Assess saved answer",
            "epic_complete": "Check epic completion",
        }[action]
        subject = request.get("target_item") or request.get("item", {}).get("id")
        if action == "decision":
            subject = request["submission"]["item_id"]
        elif action == "epic_complete":
            subject = request["epic"]
        return f"Backlog — {label}" + (f" — {subject}" if subject else "")
    return f"Harness — {Path(cwd).name}"


class CodexAdapter:
    def __init__(
        self, model=None, effort="high", codex_bin=None, *, auto_compact_token_limit=65000
    ):
        if type(auto_compact_token_limit) is not int or auto_compact_token_limit <= 0:
            raise ValueError("auto_compact_token_limit must be a positive integer")
        self.auto_compact_token_limit = auto_compact_token_limit
        self.model = model
        self.codex_bin = codex_bin
        self.effort = ReasoningEffort(effort)

    def run(self, *, instructions, request, schema, cwd, emit):
        # SDK owns app-server transport. Its child inherits the invocation group,
        # allowing the existing harness timeout/exit path to reap both processes.
        with Codex(CodexConfig(cwd=str(cwd), codex_bin=self.codex_bin)) as client:
            ephemeral = routine_backlog_scan(request) and not show_scan_chats(cwd)
            # These assignments can author wording that gets published in the work item.
            authors_item = drafts_item_decision(request) or request.get("action") in {
                "assess_recovery",
                "assess_reconciliation",
                "failure",
            }
            model, effort = self.model, self.effort
            # Explicit operator selection takes precedence over the authoring default.
            if authors_item and model is None:
                model, effort = "gpt-6.3-astra", ReasoningEffort("high")
            thread = client.thread_start(
                ephemeral=True if ephemeral else None,
                cwd=str(cwd),
                model=model,
                **(
                    {"sandbox": Sandbox.read_only}
                    if request.get("action")
                    in {
                        "assess_recovery",
                        "assess_failure",
                        "assess_reconciliation",
                        "assess_decision",
                        "observe_recovery",
                        "blocked_items",
                    }
                    else {}
                ),
                developer_instructions=instructions,
                # Bound tool output; allow measured compaction trials per invocation.
                config={
                    "tool_output_token_limit": 2000,
                    "model_auto_compact_token_limit": self.auto_compact_token_limit,
                },
                approval_mode=ApprovalMode.deny_all,
            )
            execution_path = None
            turn_input = json.dumps(request)
            if request.get("action") == "assess_decision":
                from .human_submission import atomic_json

                execution_path = Path(os.environ["HARNESS_RESULT"]).with_name("sdk-execution.json")
                execution = {
                    "schema_version": 1,
                    "codex_bin": self.codex_bin,
                    "request": request,
                    "cwd": str(cwd),
                    "thread_id": thread.id,
                    "turn_id": None,
                    "invocation": execution_path.parent.name,
                    "input": turn_input,
                    "input_sha256": hashlib.sha256(turn_input.encode()).hexdigest(),
                }
                atomic_json(execution_path, execution)
            # Requested persistence is not proof of the server's actual mode.
            try:
                confirmed = thread.read(include_turns=False).thread.ephemeral
            except (CodexError, ValueError):
                # SDK response validation can reject absent optional telemetry.
                confirmed = None
            emit(
                {
                    "event": "thread_started",
                    "thread": thread.id,
                    "ephemeral": confirmed if type(confirmed) is bool else None,
                    "requested_ephemeral": ephemeral,
                }
            )
            if not ephemeral:
                thread.set_name(thread_name(request, cwd))
            turn = thread.turn(turn_input, effort=effort, output_schema=schema)
            if execution_path is not None:
                execution["turn_id"] = turn.id
                atomic_json(execution_path, execution)
            response = None
            completed = False
            for notification in turn.stream():
                payload = notification.payload
                body = (
                    payload.model_dump(mode="json", by_alias=True)
                    if hasattr(payload, "model_dump")
                    else payload.params
                )
                event = {"method": notification.method, "payload": body}
                # Progress and usage are useful to operators. Streaming deltas and tool
                # transcripts can repeat megabytes of model context for one command.
                if event["method"] == "thread/tokenUsage/updated":
                    emit(event)
                if event["method"] == "turn/started":
                    emit(
                        {
                            "method": "turn/started",
                            "payload": {
                                "threadId": body.get("threadId"),
                                "turn": {
                                    key: body["turn"][key]
                                    for key in ("id", "startedAt")
                                    if key in body["turn"]
                                },
                            },
                        }
                    )
                payload = event["payload"]
                if event["method"] == "item/completed":
                    item = payload["item"]
                    if item["type"] == "agentMessage" and item.get("phase") == "commentary":
                        emit(
                            {
                                "method": "item/completed",
                                "payload": {
                                    "item": {"type": "agentMessage", "text": item["text"][:4000]}
                                },
                            }
                        )
                    if item["type"] == "agentMessage" and item.get("phase") in (
                        None,
                        "final_answer",
                    ):
                        response = item["text"]
                if event["method"] == "turn/completed":
                    completed = payload["turn"]["status"] == "completed"
                    emit(
                        {
                            "method": "turn/completed",
                            "payload": {
                                "threadId": payload.get("threadId"),
                                "turn": {
                                    key: payload["turn"][key]
                                    for key in (
                                        "id",
                                        "status",
                                        "startedAt",
                                        "completedAt",
                                        "durationMs",
                                    )
                                    if key in payload["turn"]
                                },
                            },
                        }
                    )
                    if not completed:
                        error = payload["turn"].get("error") or {}
                        if error.get("codexErrorInfo") == "usageLimitExceeded":
                            raise CodexUsageLimit("Codex returned usageLimitExceeded")
                        raise RuntimeError(f"Codex turn did not complete: {payload['turn']}")
            if not completed or response is None:
                raise RuntimeError("Codex turn ended without a completed final response")
            return json.loads(response)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model")
    parser.add_argument("--codex-bin", help="Use a specific installed Codex app-server executable")
    parser.add_argument("--effort", default="high", choices=[e.value for e in ReasoningEffort])
    parser.add_argument(
        "--auto-compact-token-limit",
        type=int,
        default=65000,
        help="Positive token threshold for automatic compaction (default: 65000)",
    )
    args = parser.parse_args()
    if args.auto_compact_token_limit <= 0:
        parser.error("--auto-compact-token-limit must be positive")
    try:
        execute(
            CodexAdapter(
                args.model,
                args.effort,
                args.codex_bin,
                auto_compact_token_limit=args.auto_compact_token_limit,
            )
        )
    except CodexUsageLimit as exc:
        print(str(exc), flush=True)
        raise SystemExit(QUOTA_EXIT) from None


if __name__ == "__main__":
    main()
