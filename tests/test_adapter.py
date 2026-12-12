"""SDK wire tests without model calls; alternate backend contract and cleanup."""

import asyncio
import hashlib
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from backlog_harness import codex_circuit
from backlog_harness.adapter import execute, instructions_for, schema_for
from backlog_harness.codex_circuit import RETRY_SECONDS, CodexDeferred
from backlog_harness.dispatch_receipts import DispatchReceipts
from backlog_harness.engine import Harness
from backlog_harness.process import Agents, Process

SERVER = Path(__file__).parent / "fixtures/codex_server.py"


def test_another_adapter_uses_same_request_result_and_event_contract(tmp_path, monkeypatch, capsys):
    request = {"role": "development", "instruction": "Deliver this item"}
    source, target = tmp_path / "request.json", tmp_path / "result.json"
    source.write_text(json.dumps(request))
    monkeypatch.setenv("HARNESS_REQUEST", str(source))
    monkeypatch.setenv("HARNESS_RESULT", str(target))
    monkeypatch.chdir(tmp_path)

    class AlternateAdapter:
        def run(self, *, instructions, request, schema, cwd, emit):
            assert cwd == tmp_path
            assert request["instruction"] == "Deliver this item"
            assert "development agent" in instructions
            assert schema["properties"]["status"]["enum"] == [
                "success",
                "failed",
                "user_action_required",
                "waiting",
                "blocked",
            ]
            emit({"activity": "delivered"})
            return {"status": "success", "transient": False, "detail": "done"}

    execute(AlternateAdapter())
    assert json.loads(target.read_text())["status"] == "success"
    assert json.loads(capsys.readouterr().out) == {"activity": "delivered"}
    assert not target.with_suffix(".tmp").exists()


async def sdk_process(tmp_path, mode, request=None):
    capture = tmp_path / "rpc.jsonl"
    # Replace only the SDK's external app-server executable, not the SDK itself.
    runner = tmp_path / "run_adapter.py"
    runner.write_text(
        "from openai_codex import Codex, CodexConfig\n"
        "from backlog_harness import codex\n"
        f"codex.Codex = lambda config: Codex(CodexConfig(cwd=config.cwd, launch_args_override="
        f"{(sys.executable, str(SERVER.resolve()), str(capture), mode)!r}))\n"
        "codex.main()\n"
    )
    events = []
    process = await Process.start(
        [sys.executable, str(runner), "--model", "chosen-model", "--effort", "high"],
        request or {"role": "access", "action": "ready", "limit": 1},
        tmp_path,
        tmp_path / "state",
        lambda event, **fields: events.append((event, fields)),
    )
    return process, capture, events


def test_codex_sdk_transmits_instructions_schema_and_streams_activity(tmp_path):
    async def scenario():
        process, capture, events = await sdk_process(tmp_path, "success")
        assert await process.response() == {"items": []}, process.output_path.read_text()
        assert process.process.returncode == 0
        calls = [json.loads(line) for line in capture.read_text().splitlines()]
        start = next(c["params"] for c in calls if c["method"] == "thread/start")
        turn = next(c["params"] for c in calls if c["method"] == "turn/start")
        assert start["model"] == "chosen-model"
        assert start["cwd"] == str(tmp_path)
        assert "claim-free mode skip claim helper operations" in start["developerInstructions"]
        assert "source of the approval requirement" in start["developerInstructions"]
        assert "access agent" in start["developerInstructions"]
        assert "self-archive this chat" not in start["developerInstructions"]
        assert start["ephemeral"] is True
        assert "sandbox" not in start
        assert start["approvalPolicy"] == "never"
        assert turn["effort"] == "high"
        assert turn["outputSchema"]["required"] == ["items"]
        assert json.loads(turn["input"][0]["text"])["limit"] == 1
        output = "".join(fields["text"] for event, fields in events if event == "agent_output")
        assert '"thread": "thread-fixture"' in output
        assert '"text": "Working"' in output
        assert '"totalTokens": 14' in output
        messages = [json.loads(line) for line in output.splitlines() if line.startswith("{")]
        assert next(m for m in messages if m.get("event") == "thread_started")["ephemeral"] is True
        started = next(m["payload"] for m in messages if m.get("method") == "turn/started")
        assert started == {
            "threadId": "thread-fixture",
            "turn": {"id": "turn-fixture", "startedAt": 100},
        }
        completed = next(m["payload"] for m in messages if m.get("method") == "turn/completed")
        assert completed == {
            "threadId": "thread-fixture",
            "turn": {
                "id": "turn-fixture",
                "status": "completed",
                "startedAt": 100,
                "completedAt": 102,
                "durationMs": 2000,
            },
        }

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "mode, confirmed",
    [
        ("persistent_mismatch", False),
        ("read_failure", None),
        ("read_missing_mode", None),
        ("read_null_mode", None),
    ],
)
def test_persistence_signal_uses_confirmation_not_request(tmp_path, mode, confirmed):
    async def scenario():
        process, _, events = await sdk_process(tmp_path, mode)
        assert await process.response() == {"items": []}
        output = "".join(fields["text"] for event, fields in events if event == "agent_output")
        messages = [json.loads(line) for line in output.splitlines() if line.startswith("{")]
        started = next(m for m in messages if m.get("event") == "thread_started")
        assert started["requested_ephemeral"] is True
        assert started["ephemeral"] is confirmed

    asyncio.run(scenario())


def test_saved_decision_assessment_enforces_readonly_sdk_sandbox(tmp_path):
    async def scenario():
        process, capture, _ = await sdk_process(
            tmp_path, "assessment", {"role": "access", "action": "assess_decision"}
        )
        result = await process.response()
        assert result["action"] == "needs_answer", process.output_path.read_text()
        calls = [json.loads(line) for line in capture.read_text().splitlines()]
        start = next(c["params"] for c in calls if c["method"] == "thread/start")
        assert start["sandbox"] == "read-only"
        assert "Never perform the work or update the item" in start["developerInstructions"]
        schema = schema_for({"role": "access", "action": "assess_decision"})
        assert set(schema["required"]) == {
            "decision_id",
            "revision",
            "action",
            "reason",
            "next_action",
        }
        execution = json.loads((process.result.parent / "sdk-execution.json").read_text())
        assert process.result.parent.stat().st_mode & 0o077 == 0
        assert "codex_bin" in execution
        assert execution["thread_id"] == "thread-fixture"
        assert execution["turn_id"] == "turn-fixture"
        assert execution["cwd"] == str(tmp_path)
        assert execution["request"] == {"role": "access", "action": "assess_decision"}

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "change",
    [
        "completed",
        "failed",
        "interrupted",
        "missing turn identity",
        "no identity",
        "wrong request",
        "wrong cwd",
        "wrong thread",
        "wrong turn",
        "active",
        "inProgress",
        "no completed time",
        "more turns",
        "partial items",
        "steered input",
        "different input",
        "no final",
        "duplicate final",
        "invalid final",
        "malformed identity",
    ],
)
def test_reconcile_assessment_reads_exact_terminal_sdk_turn(tmp_path, monkeypatch, change):
    from openai_codex import CodexConfig
    from openai_codex.async_client import AsyncCodexClient

    from backlog_harness import codex

    capture = tmp_path / "read.jsonl"
    request = {"role": "access", "action": "assess_decision", "evidence": {"exact": " café\n "}}
    result = {
        "decision_id": "d",
        "revision": "r",
        "action": "resume",
        "reason": "Selected change.",
        "next_action": "Continue.",
    }
    execution = {
        "schema_version": 1,
        "request": request,
        "cwd": str(tmp_path),
        "thread_id": "thread-fixture",
        "turn_id": "turn-fixture",
        "invocation": tmp_path.name,
        "input": json.dumps(request),
        "input_sha256": hashlib.sha256(json.dumps(request).encode()).hexdigest(),
    }
    user = {
        "type": "userMessage",
        "id": "input",
        "content": [{"type": "text", "text": json.dumps(request), "text_elements": []}],
    }
    final = {
        "type": "agentMessage",
        "id": "final",
        "phase": "final_answer",
        "text": json.dumps(result),
    }
    turn = {
        "id": "turn-fixture",
        "status": change if change in {"failed", "interrupted"} else "completed",
        "items": [user, final],
        "itemsView": "full",
        "completedAt": 123,
    }
    thread = {
        "id": "thread-fixture",
        "sessionId": "session-fixture",
        "cliVersion": "fixture",
        "createdAt": 1,
        "updatedAt": 123,
        "cwd": str(tmp_path),
        "ephemeral": False,
        "modelProvider": "openai",
        "preview": "",
        "source": "exec",
        "status": {"type": "idle"},
        "turns": [turn],
    }
    if change == "missing turn identity":
        execution["turn_id"] = None
    elif change == "wrong request":
        execution["request"] = {}
    elif change == "wrong cwd":
        thread["cwd"] = str(tmp_path / "other")
    elif change == "wrong thread":
        thread["id"] = "another"
    elif change == "wrong turn":
        turn["id"] = "another"
    elif change == "active":
        thread["status"] = {"type": "active", "activeFlags": []}
    elif change == "inProgress":
        turn["status"] = "inProgress"
    elif change == "no completed time":
        turn["completedAt"] = None
    elif change == "more turns":
        thread["turns"].append({**turn, "id": "newer"})
    elif change == "partial items":
        turn["itemsView"] = "summary"
    elif change == "steered input":
        turn["items"].append({**user, "id": "steer"})
    elif change == "different input":
        user["content"][0]["text"] = "{}"
    elif change == "no final":
        turn["items"] = [user]
    elif change == "duplicate final":
        turn["items"].append({**final, "id": "extra"})
    elif change == "invalid final":
        final["text"] = "invalid JSON"
    if change != "no identity":
        (tmp_path / "sdk-execution.json").write_text(
            json.dumps([] if change == "malformed identity" else execution)
        )
    capture.with_suffix(".thread.json").write_text(json.dumps(thread))
    def client(config):
        assert config.codex_bin == ("/chosen/codex" if change == "completed" else None)
        return AsyncCodexClient(
            CodexConfig(
                cwd=config.cwd,
                launch_args_override=(sys.executable, str(SERVER.resolve()), str(capture), "read"),
            )
        )

    monkeypatch.setattr(codex, "AsyncCodexClient", client)
    if change in {"completed", "failed", "interrupted"}:
        access = []
        if change == "completed":
            execution["codex_bin"] = "/chosen/codex"
            (tmp_path / "sdk-execution.json").write_text(json.dumps(execution))
            with pytest.raises(ValueError, match="binding changed"):
                asyncio.run(codex.reconcile_assessment(tmp_path, request, tmp_path))
            access = ["python", "-m", "backlog_harness.codex", "--codex-bi", "/chosen/codex"]
        observed = asyncio.run(codex.reconcile_assessment(tmp_path, request, tmp_path, access=access))
        assert observed["turn_id"] == "turn-fixture" and observed["completed_at"] == 123
        assert observed["result"] == (None if change in {"failed", "interrupted"} else result)
    else:
        with pytest.raises((ValueError, RuntimeError)):
            asyncio.run(codex.reconcile_assessment(tmp_path, request, tmp_path))
    if capture.exists():
        calls = [json.loads(line) for line in capture.read_text().splitlines()]
        assert [c["method"] for c in calls if "id" in c] == ["initialize", "thread/read"]
        assert calls[-1]["params"]["includeTurns"] is True


@pytest.mark.parametrize(
    "mode", ["failed", "interrupted", "missing", "malformed", "array", "disconnect"]
)
def test_sdk_failure_does_not_publish_a_success_result(tmp_path, mode):
    async def scenario():
        process, capture, _ = await sdk_process(tmp_path, mode)
        assert await process.response() is None
        assert process.process.returncode != 0
        expected = {
            "failed": "Codex turn did not complete",
            "interrupted": "Codex turn did not complete",
            "missing": "without a completed final response",
            "malformed": "JSONDecodeError",
            "array": "Agent result must be an object",
            "disconnect": "closed stdout",
        }
        assert expected[mode] in process.output_path.read_text()
        assert not process.result.exists()
        calls = [json.loads(line) for line in capture.read_text().splitlines()]
        assert any(c["method"] == "turn/start" for c in calls)

    asyncio.run(scenario())


def test_usage_limit_defers_codex_roles_across_restart_and_allows_one_slow_probe(
    tmp_path, monkeypatch
):
    now = 10_000.0
    monkeypatch.setattr(codex_circuit, "time", SimpleNamespace(time=lambda: now))
    capture, mode = tmp_path / "rpc.jsonl", tmp_path / "mode"
    server = (sys.executable, str(SERVER.resolve()), str(capture))
    command = [
        sys.executable,
        "-c",
        (
            "import sys\n"
            "from pathlib import Path\n"
            "from openai_codex import Codex, CodexConfig\n"
            "from backlog_harness import codex\n"
            f"mode = Path({str(mode)!r}).read_text()\n"
            f"args = {server!r}\n"
            "codex.Codex = lambda config: Codex(CodexConfig(cwd=config.cwd, "
            "launch_args_override=(*args, mode)))\n"
            "del sys.argv[1:]\n"
            "codex.main()"
        ),
        "-m",
        "backlog_harness.codex",
    ]
    config = {
        "project": str(tmp_path),
        "state": str(tmp_path / "state"),
        "access": command,
        "development": command,
        "merge": command,
        "spending_gate": str(tmp_path / "spending.json"),
        "spending_admissions": True,
    }
    # Give each simulated invocation its own approved item. Quota recovery
    # must work across items without relying on an unbudgeted scan.
    (tmp_path / "backlog").mkdir()
    windows = {}
    for item in ("inspect", "next", "alternate", "probe", "retry", "normal"):
        relative = f"backlog/{item}.md"
        (tmp_path / relative).write_bytes(b"approved")
        windows[item] = {
            "item_id": item,
            "window_id": item,
            "approval_id": item,
            "canonical_path": relative,
            "canonical_revision": hashlib.sha256(relative.encode() + b"\0approved").hexdigest(),
            "covered_receipts": [],
            "cost_usd": 0,
            "budget": {
                "status": "approved",
                "approval_id": item,
                "cap_usd": 1,
                "spent_usd": 0,
                "telemetry_coverage": "complete",
                "admission_allowed": True,
            },
        }
    (tmp_path / "item-budget-current.json").write_text(
        json.dumps(
            {
                "repository": str(tmp_path),
                "items": {key: key for key in windows},
                "windows": windows,
            }
        )
    )
    events = []

    def emit(event, **fields):
        events.append((event, fields))

    class Tracker:
        def __init__(self, item):
            self.item = item

        async def dispatch_events(self, **scope):
            return [("ready", self.item, "ready-revision")]

    def controller(agents, item):
        return Harness(
            agents,
            agents.deliver,
            agents.integrate,
            emit,
            receipts=DispatchReceipts(Path(config["state"])),
            work_item_provider=Tracker(item),
        )

    async def scenario():
        nonlocal now
        mode.write_text("quota")
        agents = Agents(config, emit)
        runner = controller(agents, "inspect")
        await runner.cycle()
        await runner.preparing["inspect"]
        assert "inspect" in runner.receipts.stopped_assignment_checks()
        assert any(
            event == "agent_result" and fields["result_state"] == "codex_usage_limit"
            for event, fields in events
        )
        restarted = Agents(config, emit)
        runner = controller(restarted, "next")
        runner.receipts.recover()
        assert restarted.codex_circuit.retry_at() == now + RETRY_SECONDS
        for _ in range(5):
            now += 120
            await runner.cycle()
            assert not runner.preparing and not runner.active
            for role in ("access", "development", "merge"):
                with pytest.raises(CodexDeferred):
                    await restarted.start(role, {})
        # Commands for other backends do not inherit the Codex quota.
        alternate = Agents({**config, "merge": [sys.executable, "-c", "pass"]}, emit)
        assert (
            await (await alternate.start("merge", {"target_item": "alternate"})).response() is None
        )

        now = restarted.codex_circuit.retry_at()
        mode.write_text("failed")
        probe = await restarted.start(
            "access", {"action": "ready", "limit": 1, "target_item": "probe"}
        )
        # An overdue probe can still be live. The lease keeps the next probe out.
        now += RETRY_SECONDS
        assert agents.codex_delayed("merge")
        with pytest.raises(CodexDeferred, match="probe is in progress"):
            await agents.start("merge", {})
        assert await probe.response() is None
        assert restarted.codex_circuit.retry_at() == now + RETRY_SECONDS
        with pytest.raises(CodexDeferred):
            await restarted.ask("ready", limit=1)

        now += RETRY_SECONDS
        mode.write_text("success")
        assert await restarted.ask("ready", limit=1, target_item="retry") == {"items": []}
        assert agents.codex_circuit.retry_at() is None
        assert await agents.ask("ready", limit=1, target_item="normal") == {"items": []}
        assert [event for event, _ in events if event.startswith("codex_circuit_")] == [
            "codex_circuit_opened",
            "codex_circuit_probe_started",
            "codex_circuit_probe_failed",
            "codex_circuit_probe_started",
            "codex_circuit_closed",
        ]
        assert sum(event == "agent_started" for event, _ in events) == 5

    asyncio.run(scenario())


def test_cancellation_reaps_sdk_app_server(tmp_path):
    async def scenario():
        process, capture, _ = await sdk_process(tmp_path, "block")
        try:

            async def ready():
                while not capture.with_suffix(".pid").exists():
                    await asyncio.sleep(0.01)

            await asyncio.wait_for(ready(), 10)
            pid = int(capture.with_suffix(".pid").read_text())
            assert os.getpgid(pid) == process.process.pid
            await process.kill()

            async def stopped():
                while True:
                    try:
                        os.kill(pid, 0)
                    except ProcessLookupError:
                        return
                    await asyncio.sleep(0.01)

            await asyncio.wait_for(stopped(), 5)
            assert not process.result.exists()
        finally:
            await process.kill()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("assignment", "expected_name"),
    [
        ({"role": "access", "action": "assess_recovery"}, "Backlog — Assess next step"),
        ({"role": "access", "action": "assess_reconciliation"}, "Backlog — Assess lifecycle"),
        ({"role": "access", "action": "unblock"}, "Backlog — Reassess blocker"),
        ({"role": "access", "action": "escalate"}, "Backlog — Request user action"),
        ({"role": "access", "action": "ready"}, None),
        ({"role": "access", "action": "ready"}, "Backlog — Find ready work"),
        ({"role": "access", "action": "reconcile"}, "Backlog — Reconcile lifecycle"),
        ({"role": "access", "action": "reconcile"}, None),
        (
            {"role": "access", "action": "status", "item": {"id": "fix"}},
            "Backlog — Check status — fix",
        ),
        (
            {"role": "access", "action": "failure", "item": {"id": "fix"}},
            "Backlog — Record failure — fix",
        ),
        ({"role": "access", "action": "hold", "item": {"id": "fix"}}, "Backlog — Hold item — fix"),
        (
            {"role": "access", "action": "decision", "submission": {"item_id": "fix"}},
            "Backlog — Process decision — fix",
        ),
        (
            {"role": "access", "action": "epic_complete", "epic": "release"},
            "Backlog — Check epic completion — release",
        ),
        ({"role": "development", "item": {"id": "fix"}}, "Develop — fix"),
        ({"role": "merge"}, "Merge — {project}"),
        ({"instruction": "Return receipt"}, "Harness — {project}"),
    ],
)
@pytest.mark.parametrize("configured_model", ["gpt-6.2-sol", None])
def test_exact_instructions_are_received_by_sdk_server(
    tmp_path, monkeypatch, assignment, expected_name, configured_model
):
    from openai_codex import Codex, CodexConfig

    from backlog_harness import codex

    if expected_name in {"Backlog — Find ready work", "Backlog — Reconcile lifecycle"}:
        settings = tmp_path / ".agent-ops"
        settings.mkdir()
        (settings / "backlog-chat-history.json").write_text("true")
    capture = tmp_path / "received.jsonl"
    monkeypatch.setattr(
        codex,
        "Codex",
        lambda config: Codex(
            CodexConfig(
                cwd=config.cwd,
                launch_args_override=(
                    sys.executable,
                    str(SERVER.resolve()),
                    str(capture),
                    "success",
                ),
            )
        ),
    )
    instructions = 'Follow the assigned provider.\nPreserve café.txt and literal "$HOME".\n'
    schema = {"type": "object", "properties": {"items": {"type": "array"}}, "required": ["items"]}
    emitted = []
    result = codex.CodexAdapter(model=configured_model, effort="low").run(
        instructions=instructions,
        request=assignment,
        schema=schema,
        cwd=tmp_path,
        emit=emitted.append,
    )
    assert result == {"items": []}
    calls = [json.loads(line) for line in capture.read_text().splitlines()]
    start = next(c["params"] for c in calls if c["method"] == "thread/start")
    turn = next(c["params"] for c in calls if c["method"] == "turn/start")
    author = assignment.get("role") in {"development", "merge"} or assignment.get("action") in {
        "ready",
        "reconcile",
        "decision",
        "failure",
        "assess_recovery",
        "assess_reconciliation",
        "escalate",
        "unblock",
    }
    expected = (
        ("gpt-6.3-astra", "high")
        if author and configured_model is None
        else (configured_model, "low")
    )
    assert (start.get("model"), turn["effort"]) == expected
    assert bool(start.get("ephemeral")) == (expected_name is None)
    assert next(e for e in emitted if e.get("event") == "thread_started")["ephemeral"] is (
        expected_name is None
    )
    names = [c["params"] for c in calls if c["method"] == "thread/name/set"]
    if expected_name is None:
        assert not names
    else:
        name = names[0]
        assert name == {
            "threadId": "thread-fixture",
            "name": expected_name.format(project=tmp_path.name),
        }
        methods = [c["method"] for c in calls]
        assert methods.index("thread/start") < methods.index("thread/name/set")
        assert methods.index("thread/name/set") < methods.index("turn/start")
    assert start["developerInstructions"] == instructions
    expected_config = {"tool_output_token_limit": 2000, "model_auto_compact_token_limit": 65000}
    assert start.get("config") == expected_config
    assert json.loads(turn["input"][0]["text"]) == assignment
    assert turn["outputSchema"] == schema


def test_sdk_entry_point_has_no_cli_or_context_file_escape_hatches():
    import subprocess

    result = subprocess.run(
        [sys.executable, "-m", "backlog_harness.codex", "--help"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "--model" in result.stdout
    assert "--effort" in result.stdout
    for removed in ("--executable", "--profile", "--context-file"):
        assert removed not in result.stdout


@pytest.mark.skipif(
    os.environ.get("RUN_CODEX_LIVE") != "1", reason="Opt-in authenticated model call"
)
def test_live_codex_receives_instructions(tmp_path):
    import secrets
    import subprocess

    from backlog_harness.codex import CodexAdapter

    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    nonce = secrets.token_hex(16)
    instructions = (
        "Isolated instruction-delivery test. Do not use tools or read files. "
        f"Return a JSON object whose receipt field is exactly {nonce}."
    )
    schema = {
        "type": "object",
        "properties": {"receipt": {"type": "string"}},
        "required": ["receipt"],
        "additionalProperties": False,
    }
    events = []
    result = CodexAdapter(model="gpt-6-luna").run(
        instructions=instructions,
        request={"instruction": "Return the receipt required by your developer instructions."},
        schema=schema,
        cwd=tmp_path,
        emit=events.append,
    )
    (tmp_path / "sdk-events.json").write_text(json.dumps(events, indent=2))
    assert result == {"receipt": nonce}
    assert any(e.get("method") == "turn/completed" for e in events)


@pytest.mark.parametrize("role", ["access", "merge", "development", "unblock"])
def test_agents_leave_chat_archiving_to_mechanical_cleanup(role):
    instructions = instructions_for({"role": role})
    assert "self-archive" not in instructions
    assert "archive tool" not in instructions


def test_hold_instructions_preserve_authority_and_require_durable_readback():
    instructions = instructions_for({"role": "access", "action": "hold"})
    assert "supplied reason and authority" in instructions
    assert "user's recorded decision to deprioritize" in instructions
    assert "updated=false if the user did not deprioritize" in instructions
    assert "verify committed readback before returning updated=true" in instructions
    assert "distinguish that local commit from publication by delivery merge" in instructions


@pytest.mark.parametrize(
    "request_fields",
    [
        {"role": "development"},
        {"role": "merge"},
        *(
            {"role": "access", "action": action}
            for action in (
                "assess_recovery",
                "assess_reconciliation",
                "ready",
                "reconcile",
                "unblock",
                "escalate",
                "decision",
            )
        ),
    ],
)
def test_question_authors_receive_the_same_wording_rules(request_fields):
    prompt = instructions_for(request_fields)
    for rule in (
        "exact action",
        "immediately before the question",
        "still needs a decision",
        "quote the recorded choice",
        "what the user can observe",
        "who will act",
        "order they will happen",
        "parallel verb phrases",
        "which step is uncertain",
        "item title in the heading",
    ):
        assert rule in prompt


def test_observing_a_saved_question_does_not_request_a_rewrite():
    prompt = instructions_for({"role": "access", "action": "observe_recovery"})
    assert "Do not change the tracker" in prompt
    assert "drafting a new question" not in prompt


def test_recovery_role_boundaries_and_structured_result():
    for action in ("blocked_items", "observe_recovery"):
        prompt = instructions_for({"role": "access", "action": action})
        assert "Do not change the tracker or perform the work" in prompt
    assess = {"role": "access", "action": "assess_recovery"}
    assert "Never perform the work or update the item" in instructions_for(assess)
    schema = schema_for(assess)
    assert set(schema["required"]) == {"next_status", "work_item_update"}
    assert set(schema["properties"]["next_status"]["enum"]) == {
        "Ready",
        "Awaiting Review",
        "User Action Required",
        "Keep",
    }
    assert schema_for({"role": "access", "action": "reconcile"}) == schema_for(
        {"role": "access", "action": "unblock"}
    )
    assert (
        "checkpoint"
        in schema_for({"role": "development", "allow_checkpoint": True})["properties"]["status"][
            "enum"
        ]
    )


@pytest.mark.parametrize("role", ["development", "merge"])
def test_delivery_roles_bound_context_without_weakening_acceptance(role):
    prompt = instructions_for({"role": role})
    for contract in (
        "fork_turns=none",
        "exact base and candidate",
        "2000 output tokens",
        "60-second wait",
        "procedure for this provider operation",
        "conditional, not startup tasks",
        "never load whole logs containing repeated token counters",
        "limiting writes and staging to owned paths",
        "Do not hash the entire workspace",
        "Verify the actual candidate, evidence and deployed artifacts",
        "truncated output as complete evidence",
        "independently inspects authoritative source",
        "candidate, inputs and requirements still match",
        "deployed verification",
    ):
        assert contract in prompt
    assert "For access failure" not in prompt


def test_merge_prompt_reconciles_landed_work_before_repeating():
    prompt = instructions_for({"role": "merge"})
    assert "reconcile work already landed" in prompt
    assert "do not relabel" in prompt
    assert "Original acceptance does not accept changed behavior" in prompt
    assert "committed readback" in prompt
    assert "configured provider and delivery skills" in prompt


@pytest.mark.parametrize(
    "action",
    [
        "blocked_items",
        "observe_recovery",
        "assess_reconciliation",
        "assess_recovery",
        "ready",
        "reconcile",
        "status",
    ],
)
def test_access_context_bounds_preserve_requested_operation(action):
    prompt = instructions_for({"role": "access", "action": action})
    assert "2000 output tokens" in prompt
    assert "Preserve its authority boundary" in prompt
    assert "snapshot, assignment and evidence paths" in prompt
    assert "truncated output is not complete evidence" in prompt


def test_explicit_runtime_reaches_sdk_config(tmp_path, monkeypatch):
    from backlog_harness import codex

    captured = []

    class ConfigObserved(Exception):
        pass

    def capture(config):
        captured.append(config)
        raise ConfigObserved

    monkeypatch.setattr(codex, "Codex", capture)
    monkeypatch.setattr(
        sys, "argv", ["adapter", "--codex-bin", "/chosen/codex", "--model", "gpt-6.2-sol"]
    )

    def execute(adapter):
        assert adapter.model == "gpt-6.2-sol"
        with pytest.raises(ConfigObserved):
            adapter.run(instructions="", request={}, schema={}, cwd=tmp_path, emit=lambda _: None)

    monkeypatch.setattr(codex, "execute", execute)
    codex.main()
    assert captured[0].codex_bin == "/chosen/codex"
    assert captured[0].cwd == str(tmp_path)


@pytest.mark.parametrize("value", [0, -1, True, 1.5])
def test_compaction_threshold_rejects_invalid_values(value):
    from backlog_harness.codex import CodexAdapter

    with pytest.raises(ValueError, match="positive integer"):
        CodexAdapter(auto_compact_token_limit=value)


@pytest.mark.parametrize("value", ["0", "-1", "abc"])
def test_cli_rejects_invalid_compaction_threshold(monkeypatch, value):
    from backlog_harness import codex

    monkeypatch.setattr(sys, "argv", ["adapter", "--auto-compact-token-limit", value])
    with pytest.raises(SystemExit) as error:
        codex.main()
    assert error.value.code == 2


def test_custom_compaction_threshold_reaches_sdk_server(tmp_path, monkeypatch):
    from openai_codex import Codex, CodexConfig

    from backlog_harness import codex

    capture = tmp_path / "received.jsonl"
    monkeypatch.setattr(
        codex,
        "Codex",
        lambda config: Codex(
            CodexConfig(
                cwd=config.cwd,
                launch_args_override=(
                    sys.executable,
                    str(SERVER.resolve()),
                    str(capture),
                    "success",
                ),
            )
        ),
    )
    monkeypatch.setattr(sys, "argv", ["adapter", "--auto-compact-token-limit", "100000"])
    monkeypatch.setattr(
        codex,
        "execute",
        lambda adapter: adapter.run(
            instructions="", request={}, schema={}, cwd=tmp_path, emit=lambda _: None
        ),
    )
    codex.main()
    calls = [json.loads(line) for line in capture.read_text().splitlines()]
    start = next(c["params"] for c in calls if c["method"] == "thread/start")
    assert start["config"] == {
        "tool_output_token_limit": 2000,
        "model_auto_compact_token_limit": 100000,
    }
