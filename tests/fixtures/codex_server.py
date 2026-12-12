"""Local JSON-RPC server double used through the real Codex Python SDK."""

import json
import os
import sys
import time
from pathlib import Path

capture, mode = Path(sys.argv[1]), sys.argv[2]


def send(value):
    print(json.dumps(value), flush=True)


for line in sys.stdin:
    message = json.loads(line)
    with capture.open("a") as out:
        out.write(json.dumps(message) + "\n")
    method = message["method"]
    if "id" not in message:
        continue
    if method == "initialize":
        result = {
            "userAgent": "codex/0.160.0",
            "serverInfo": {"name": "codex", "version": "0.160.0"},
        }
    elif method == "thread/start":
        result = {
            "approvalPolicy": "never",
            "approvalsReviewer": "user",
            "cwd": str(Path.cwd()),
            "model": "fixture",
            "modelProvider": "openai",
            "sandbox": {"type": "readOnly"},
            "thread": {
                "id": "thread-fixture",
                "sessionId": "session-fixture",
                "cliVersion": "fixture",
                "createdAt": 1,
                "updatedAt": 1,
                "cwd": str(Path.cwd()),
                "ephemeral": False
                if mode == "persistent_mismatch"
                else bool(message["params"].get("ephemeral")),
                "modelProvider": "openai",
                "preview": "",
                "source": "exec",
                "status": {"type": "idle"},
                "turns": [],
            },
        }
        started_thread = result["thread"]
    elif method == "thread/read":
        if mode == "read":
            result = {"thread": json.loads(capture.with_suffix(".thread.json").read_text())}
        elif mode == "read_failure":
            send(
                {"id": message["id"], "error": {"code": -32000, "message": "Metadata unavailable"}}
            )
            continue
        else:
            metadata = dict(started_thread)
            if mode == "read_missing_mode":
                metadata.pop("ephemeral")
            if mode == "read_null_mode":
                metadata["ephemeral"] = None
            result = {"thread": metadata}
    elif method == "thread/name/set":
        result = {}
    elif method == "turn/start":
        result = {
            "turn": {"id": "turn-fixture", "items": [], "itemsView": "full", "status": "inProgress"}
        }
    else:
        raise AssertionError(method)
    send({"id": message["id"], "result": result})
    if method != "turn/start":
        continue
    send(
        {
            "method": "fixture/progress",
            "params": {
                "threadId": "thread-fixture",
                "turnId": "turn-fixture",
                "text": "future event",
            },
        }
    )
    send(
        {
            "method": "item/completed",
            "params": {
                "threadId": "thread-fixture",
                "turnId": "turn-fixture",
                "item": {"type": "plan", "id": "plan", "text": "Do the assignment"},
            },
        }
    )
    if mode == "success":
        usage = {
            "inputTokens": 10,
            "cachedInputTokens": 2,
            "outputTokens": 4,
            "reasoningOutputTokens": 1,
            "totalTokens": 14,
        }
        send(
            {
                "method": "turn/started",
                "params": {
                    "threadId": "thread-fixture",
                    "turn": {
                        "id": "turn-fixture",
                        "status": "inProgress",
                        "items": [],
                        "itemsView": "full",
                        "startedAt": 100,
                    },
                },
            }
        )
        send(
            {
                "method": "thread/tokenUsage/updated",
                "params": {
                    "threadId": "thread-fixture",
                    "turnId": "turn-fixture",
                    "tokenUsage": {"last": usage, "total": usage},
                },
            }
        )
    if mode == "block":
        capture.with_suffix(".pid").write_text(str(os.getpid()))
        time.sleep(60)
    if mode == "disconnect":
        sys.exit(0)
    item = {"type": "agentMessage", "id": "comment", "phase": "commentary", "text": "Working"}
    send(
        {
            "method": "item/completed",
            "params": {"threadId": "thread-fixture", "turnId": "turn-fixture", "item": item},
        }
    )
    if mode != "missing":
        value = {"items": []}
        if mode == "assessment":
            value = {
                "decision_id": "d",
                "revision": "r",
                "action": "needs_answer",
                "reason": "The answer asks for explanation.",
                "next_action": "Explain the choice.",
            }
        item = {
            "type": "agentMessage",
            "id": "answer",
            "phase": "final_answer",
            "text": "invalid JSON"
            if mode == "malformed"
            else json.dumps([] if mode == "array" else value),
        }
        send(
            {
                "method": "item/completed",
                "params": {"threadId": "thread-fixture", "turnId": "turn-fixture", "item": item},
            }
        )
    turn_status = {"quota": "failed", "failed": "failed", "interrupted": "interrupted"}
    error = (
        {"message": "Usage limit reached", "codexErrorInfo": "usageLimitExceeded"}
        if mode == "quota"
        else None
    )
    send(
        {
            "method": "turn/completed",
            "params": {
                "threadId": "thread-fixture",
                "turn": {
                    "id": "turn-fixture",
                    "items": [],
                    "itemsView": "full",
                    "status": turn_status.get(mode, "completed"),
                    "startedAt": 100,
                    "completedAt": 102,
                    "durationMs": 2000,
                    **({"error": error} if error else {}),
                },
            },
        }
    )
